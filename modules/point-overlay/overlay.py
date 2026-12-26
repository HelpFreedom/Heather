#!/usr/bin/env python3
"""Процесс оверлея: прозрачная поверхность wlr-layer-shell (слой overlay) поверх всего.

Запускается инструментами по требованию (client.py) и живёт недолго:
  * команды — одна JSON-строка на соединение через unix-сокет run/overlay.sock (права 0600):
      {"op": "show", "monitor": {...}, "shapes": [...], "seconds": 8, "pulse": true}
      {"op": "clear"} · {"op": "ping"} · {"op": "quit"}
  * фигуры исчезают сами через seconds (не больше 60) — время меряется часами CLOCK_BOOTTIME,
    поэтому после сна машины они не «досиживают» остаток;
  * без фигур окна нет вообще (уничтожается), а через LINGER секунд простоя процесс выходит;
  * пока идёт запись экрана — не показывает, а начавшаяся запись сразу всё убирает;
  * область ввода пустая, клавиатура не берётся: клики и клавиши проходят к игре;
  * упал процесс — композитор сам убирает его поверхность; завис главный цикл — сторожевой
    поток завершает процесс (os._exit), и окно исчезает вместе с ним.

`overlay.py --clear` — убрать всё немедленно (для горячей клавиши в dwl).
`overlay.py --spawn` — так его запускают инструменты: отцепляется двойным fork, чтобы после
выхода не остаться зомби у долгоживущего сервера инструментов.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import draw  # noqa: E402
from common import LOCK_PATH, PID_PATH, RUN_DIR, SOCK_PATH, boottime, is_recording  # noqa: E402

LINGER = 30               # секунд простоя без фигур — и процесс выходит
TICK_MS = 50              # 20 кадров в секунду — только пока фигуры на экране
RECORD_CHECK_TICKS = 10   # запись экрана проверяется каждые 0,5 с
MAX_SECONDS = 60
MAX_MSG = 512 * 1024
KINDS = {"arrow": ("x1", "y1", "x2", "y2"), "box": ("x", "y", "w", "h"),
         "circle": ("cx", "cy", "r"), "label": ("x", "y"), "marker": ("cx", "cy")}


def valid_shapes(shapes, W: float, H: float) -> list[dict]:
    """Ещё раз проверить фигуры от клиента (сокет — граница доверия)."""
    if not isinstance(shapes, list) or not shapes or len(shapes) > 12:
        raise ValueError("нужен список из 1–12 фигур")
    out = []
    for s in shapes:
        if not isinstance(s, dict) or s.get("kind") not in KINDS:
            raise ValueError("неизвестная фигура")
        d = {"kind": s["kind"]}
        for k in KINDS[s["kind"]]:
            v = s.get(k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{s['kind']}.{k} — не число")
            d[k] = float(v)
        for k in ("x", "x1", "x2", "cx"):
            if k in d:
                d[k] = min(max(d[k], -50.0), W + 50)
        for k in ("y", "y1", "y2", "cy"):
            if k in d:
                d[k] = min(max(d[k], -50.0), H + 50)
        for k in ("w", "h", "r"):
            if k in d:
                d[k] = min(max(d[k], 1.0), max(W, H) * 2)
        c = s.get("color")
        if (isinstance(c, list) and len(c) == 3
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in c)):
            d["color"] = tuple(min(max(float(x), 0.0), 1.0) for x in c)
        else:
            d["color"] = (1.0, 0.24, 0.55)
        d["label"] = " ".join(str(s.get("label") or "").split())[:41]
        if s["kind"] == "label" and not d["label"]:
            raise ValueError("пустая подпись")
        if s["kind"] == "marker":
            try:
                d["n"] = max(0, min(99, int(s.get("n", 1))))
            except (TypeError, ValueError):
                d["n"] = 1
        out.append(d)
    return out


class Controller:
    """Логика оверлея без GTK: что показывать, когда убрать. window — объект с
    present(monitor, items, bounds) -> str|None (ошибка), redraw(), hide()."""

    def __init__(self, window, *, recording=is_recording, clock=boottime, linger=LINGER):
        self.window = window
        self.recording = recording
        self.clock = clock
        self.linger = linger
        self.items: list[dict] = []
        self.bounds = (0, 0, 0, 0)
        self.visible = False
        self.deadline = 0.0
        self.pulse_on = True
        self.ticks = 0
        self.t0 = clock()
        self.idle_since = clock()
        self.quit_requested = False
        self.on_shown = None          # глушитель: главный цикл запускает такт анимации

    def handle(self, msg) -> dict:
        if not isinstance(msg, dict):
            return {"ok": False, "error": "нужен JSON-объект"}
        op = msg.get("op")
        if op == "ping":
            return {"ok": True, "visible": self.visible,
                    "left": round(max(0.0, self.deadline - self.clock()), 1) if self.visible else 0}
        if op == "clear":
            was = self.visible
            self.clear()
            return {"ok": True, "was_visible": was}
        if op == "quit":
            self.clear()
            self.quit_requested = True
            return {"ok": True}
        if op == "show":
            return self.show(msg)
        return {"ok": False, "error": f"неизвестная команда {str(op)[:20]}"}

    def show(self, msg: dict) -> dict:
        if self.recording():
            self.clear()
            return {"ok": False, "error": "идёт запись экрана", "recording": True}
        mon = msg.get("monitor")
        try:
            W, H = float(mon["width"]), float(mon["height"])
            if not (0 < W <= 20000 and 0 < H <= 20000):
                raise ValueError
            shapes = valid_shapes(msg.get("shapes"), W, H)
            seconds = float(msg.get("seconds", 8))
            if not math.isfinite(seconds):
                raise ValueError
        except (TypeError, KeyError, ValueError) as e:
            return {"ok": False, "error": f"плохая команда: {e}"}
        seconds = min(max(seconds, 1.0), MAX_SECONDS)
        items, bounds = draw.layout(shapes, W, H)
        self.items, self.bounds = items, bounds
        self.pulse_on = bool(msg.get("pulse", True))
        err = self.window.present(mon, items, bounds)
        if err:
            self.clear()
            return {"ok": False, "error": err}
        self.visible = True
        self.deadline = self.clock() + seconds
        self.ticks = 0
        if self.on_shown:
            self.on_shown()
        return {"ok": True, "seconds": seconds}

    def phase(self) -> float:
        return draw.pulse(self.clock() - self.t0) if self.pulse_on else 0.5

    def tick(self) -> bool:
        """Такт анимации (пока фигуры на экране). False — такт больше не нужен."""
        if not self.visible:
            return False
        if self.clock() >= self.deadline:
            self.clear()
            return False
        self.ticks += 1
        if self.ticks % RECORD_CHECK_TICKS == 0 and self.recording():
            self.clear()
            return False
        if self.pulse_on:
            self.window.redraw()
        return True

    def clear(self) -> None:
        if self.visible or self.items:
            self.window.hide()
        self.visible = False
        self.items = []
        self.bounds = (0, 0, 0, 0)
        self.idle_since = self.clock()

    def should_exit(self) -> bool:
        return self.quit_requested or (not self.visible
                                       and self.clock() - self.idle_since >= self.linger)

    def overdue(self, grace: float = 5.0) -> bool:
        """Для сторожа: фигуры висят дольше срока — главный цикл, похоже, завис."""
        now = self.clock()
        if self.visible:
            return now > self.deadline + grace
        return now - self.idle_since > self.linger + 15 + grace


# ---------------------------------------------------------------- GTK

def configure_layer(win, gls, gdk_monitor) -> None:
    """Слой overlay на весь монитор (поверх бара и полноэкранных окон), без клавиатуры."""
    gls.init_for_window(win)
    gls.set_namespace(win, "heather-point")
    gls.set_layer(win, gls.Layer.OVERLAY)
    for edge in (gls.Edge.TOP, gls.Edge.BOTTOM, gls.Edge.LEFT, gls.Edge.RIGHT):
        gls.set_anchor(win, edge, True)
    gls.set_exclusive_zone(win, -1)        # не отодвигаться от бара: координаты = весь монитор
    if hasattr(gls, "set_keyboard_mode"):
        gls.set_keyboard_mode(win, gls.KeyboardMode.NONE)
    else:                                  # старые gtk-layer-shell
        gls.set_keyboard_interactivity(win, False)
    gls.set_monitor(win, gdk_monitor)


def make_passthrough(gdk_window, cairo_mod) -> None:
    """Пустая область ввода: мышь проходит насквозь к окну под оверлеем."""
    if gdk_window is not None:
        gdk_window.input_shape_combine_region(cairo_mod.Region(), 0, 0)


def find_gdk_monitor(display, mon: dict):
    best = None
    for i in range(display.get_n_monitors()):
        m = display.get_monitor(i)
        g = m.get_geometry()
        if g.x == mon.get("x") and g.y == mon.get("y"):
            if g.width == mon.get("width") and g.height == mon.get("height"):
                return m
            best = best or m
    return best


class LayerWindow:
    def __init__(self, controller):
        import cairo
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import Gdk, Gtk, GtkLayerShell
        self.cairo, self.Gdk, self.Gtk, self.gls = cairo, Gdk, Gtk, GtkLayerShell
        self.ctl = controller
        self.win = None
        self.key = None
        self.bounds = (0, 0, 0, 0)

    def present(self, mon: dict, items, bounds) -> str | None:
        disp = self.Gdk.Display.get_default()
        gm = find_gdk_monitor(disp, mon) if disp else None
        if gm is None:
            return f"монитор {str(mon.get('name'))[:32]} не найден"
        key = (mon.get("x"), mon.get("y"), mon.get("width"), mon.get("height"))
        if self.win is not None and self.key != key:
            self.hide()
        self.bounds = bounds
        if self.win is None:
            self._create(gm)
            self.key = key
        self.win.show_all()
        make_passthrough(self.win.get_window(), self.cairo)
        self.win.queue_draw()
        return None

    def _create(self, gm) -> None:
        Gtk = self.Gtk
        win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        win.set_title("Хизер: указка")
        win.set_decorated(False)
        win.set_app_paintable(True)
        win.set_accept_focus(False)
        win.set_focus_on_map(False)
        visual = win.get_screen().get_rgba_visual()
        if visual is not None:
            win.set_visual(visual)
        configure_layer(win, self.gls, gm)
        win.connect("realize", lambda w: make_passthrough(w.get_window(), self.cairo))
        win.connect("map-event", lambda w, _e: make_passthrough(w.get_window(), self.cairo))
        win.connect("draw", self._on_draw)
        win.connect("delete-event", lambda *a: True)
        self.win = win
        self._logged = False

    def _on_draw(self, w, cr) -> bool:
        if not self._logged:              # одна строка в run/overlay.log — для проверки
            a = w.get_allocation()
            print(f"окно {a.width}×{a.height}", file=sys.stderr, flush=True)
            self._logged = True
        draw.draw(cr, self.ctl.items, self.ctl.phase())
        return True

    def redraw(self) -> None:
        if self.win is not None:
            x, y, w, h = self.bounds
            if w > 0 and h > 0:
                self.win.queue_draw_area(x, y, w, h)

    def hide(self) -> None:
        win, self.win, self.key = self.win, None, None
        if win is not None:
            win.hide()
            win.destroy()             # без фигур не держим ни окна, ни буфера


class Server:
    """Unix-сокет внутри главного цикла GLib: одна строка запроса — одна строка ответа."""

    def __init__(self, path: Path, handler):
        self.path = Path(path)
        self.handler = handler
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        old = os.umask(0o077)
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        s.listen(8)
        s.setblocking(False)
        self.sock = s

    def fileno(self) -> int:
        return self.sock.fileno()

    def accept_one(self) -> None:
        try:
            conn, _ = self.sock.accept()
        except (BlockingIOError, InterruptedError):
            return
        with conn:
            conn.settimeout(1.0)
            buf = b""
            try:
                while not buf.endswith(b"\n") and len(buf) < MAX_MSG:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                try:
                    msg = json.loads(buf.decode("utf-8", "replace") or "null")
                except ValueError:
                    msg = None
                try:
                    resp = self.handler(msg)
                except Exception as e:  # noqa: BLE001 — ответить, а не упасть
                    resp = {"ok": False, "error": f"сбой оверлея: {str(e)[:200]}"}
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode())
            except OSError:
                pass

    def close(self) -> None:
        try:
            self.sock.close()
        finally:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass


def acquire_lock(path: Path):
    """Один процесс оверлея на модуль. None — уже запущен другой."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def watchdog(ctl: Controller, period: float = 1.0) -> None:
    """Отдельный поток: если главный цикл завис и фигуры пересидели срок — выйти жёстко.
    Поверхность исчезает вместе с процессом."""
    while True:
        time.sleep(period)
        if ctl.overdue():
            try:
                SOCK_PATH.unlink()
            except OSError:
                pass
            os._exit(3)


def run() -> int:
    try:
        os.nice(max(0, 10 - os.nice(0)))  # низкий приоритет (10): игре — процессор, нам — остатки
    except OSError:
        pass
    os.umask(0o077)
    RUN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = acquire_lock(LOCK_PATH)
    if lock is None:
        return 0
    os.environ.setdefault("GDK_BACKEND", "wayland")
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk
    if not Gtk.init_check(sys.argv)[0]:
        print("нет Wayland-дисплея", file=sys.stderr)
        return 1

    window = LayerWindow(None)
    ctl = Controller(window)
    window.ctl = ctl                      # окно рисует то, что сейчас у контроллера
    server = Server(SOCK_PATH, ctl.handle)
    PID_PATH.write_text(str(os.getpid()))
    ticking = {"on": False}

    def tick():
        alive = ctl.tick()
        if not alive:
            ticking["on"] = False
        return alive

    def start_ticks():
        if not ticking["on"]:
            ticking["on"] = True
            GLib.timeout_add(TICK_MS, tick)

    ctl.on_shown = start_ticks

    def housekeeping():
        if ctl.visible and ctl.clock() >= ctl.deadline:     # на случай остановленного такта
            ctl.clear()
        if ctl.should_exit():
            Gtk.main_quit()
            return False
        return True

    def on_sock(_fd, _cond):
        server.accept_one()
        if ctl.quit_requested:
            GLib.idle_add(lambda: (Gtk.main_quit(), False)[1])
        return True

    def on_signal():
        ctl.clear()
        Gtk.main_quit()
        return False

    GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, server.fileno(), GLib.IOCondition.IN, on_sock)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, on_signal)
    GLib.timeout_add_seconds(2, housekeeping)
    _watch_sleep(ctl)
    threading.Thread(target=watchdog, args=(ctl,), daemon=True).start()
    try:
        Gtk.main()
    finally:
        ctl.clear()
        server.close()
        try:
            PID_PATH.unlink()
        except FileNotFoundError:
            pass
        lock.close()
    return 0


def _watch_sleep(ctl: Controller) -> None:
    """Перед сном машины убрать фигуры (после пробуждения они уже не к месту)."""
    try:
        from gi.repository import Gio
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

        def on_sleep(_c, _s, _p, _i, _sig, params):
            if params.unpack()[0]:
                ctl.clear()

        bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager",
                             "PrepareForSleep", "/org/freedesktop/login1", None,
                             Gio.DBusSignalFlags.NONE, on_sleep)
        ctl._sysbus = bus
    except Exception:
        pass


def clear_cli() -> int:
    """Горячая клавиша: убрать всё. Не отвечает сокет — завершить процесс по pid."""
    from client import request
    if request({"op": "clear"}, timeout=1.5) is not None:
        return 0
    try:
        pid = int(PID_PATH.read_text().strip())
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        if b"overlay.py" not in cmd:
            return 0
        os.kill(pid, signal.SIGTERM)
        for _ in range(10):                # завис и не слышит SIGTERM — тогда жёстко
            time.sleep(0.1)
            if not Path(f"/proc/{pid}").exists():
                return 0
        os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass
    return 0


def detach() -> None:
    """--spawn: отцепиться от запустившего (двойной fork до загрузки GTK)."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()


if __name__ == "__main__":
    if "--clear" in sys.argv[1:]:
        sys.exit(clear_cli())
    if "--spawn" in sys.argv[1:]:
        detach()
    sys.exit(run())
