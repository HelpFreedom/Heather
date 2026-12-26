"""Интерфейс (поток GTK): трей, веер, чат, пузырь.

Ядро (поток asyncio) зовёт методы этого класса из своего потока — каждый публичный метод
сам переносит работу в главный поток через GLib.idle_add. Сюда же приходят команды из
окна (JS) и из трея.

Виды окна:
  hidden — окно убрано;
  fan    — веер под иконкой трея (всплывающий: клик мимо закрывает);
  chat   — чат (всплывающий или закреплённый);
  bubble — пузырь её сообщения на неактивном мониторе (клик — развернуть в чат).
Всплывающий вид закрывается и когда ты уводишь мышь на другой монитор (dwl переключает
активный монитор) — иначе клавиатура осталась бы у чата.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from . import avatar, config, file_chooser  # noqa: E402
from .music_panel import MusicPanel  # noqa: E402
from .overlay import Catcher, Overlay  # noqa: E402
from .tray import Tray  # noqa: E402

log = logging.getLogger("heather.ui")

WAL = Path.home() / ".cache/wal/colors.json"


def monitor_at(outputs: list[dict], x, y) -> str | None:
    """Имя монитора, в который попадает точка (глобальные логические координаты)."""
    if x is None or y is None:
        return None
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError):
        return None
    if x == 0 and y == 0:
        return None                       # трей не прислал координаты
    for o in outputs:
        if (o["x"] <= x < o["x"] + o.get("width", 0)
                and o["y"] <= y < o["y"] + o.get("height", 0)):
            return o["name"]
    return None


def _main(fn):
    """Декоратор: вызов из любого потока выполняется в главном потоке GTK."""
    def wrapper(self, *a, **kw):
        GLib.idle_add(lambda: (fn(self, *a, **kw), False)[1])
    wrapper.__wrapped__ = fn                 # для тестов: тело без перехода в поток GTK
    return wrapper


class UI:
    def __init__(self):
        self.core = None                     # задаётся в main после создания ядра
        self.mainloop = None                 # GLib.MainLoop из main
        self.view = "hidden"
        self.pinned = False
        self.monitor_name: str | None = None
        self.outputs: list[dict] = []
        self.capture_restore: str | None = None
        self._picking_files = False
        self._hide_timer = 0
        self.overlay = Overlay(self._on_js)
        self.catchers: dict[str, Catcher] = {}   # ловушки клика мимо на других мониторах
        self.music = MusicPanel(self.overlay.push)   # панель плеера под чатом
        self.tray = Tray(str(config.SELF / "portrait.jpg"),
                         on_activate=lambda x, y: self.toggle_fan(x, y),
                         on_context=lambda x, y: self.toggle_chat(x, y),
                         on_secondary=lambda x, y: self.toggle_chat(x, y))
        self.colors = self._load_colors()
        self.tray.update(colors=self.colors)
        self._watch_wal()
        self._watch_logind()

    def attach(self, core) -> None:
        self.core = core
        self.pinned = bool(core.store.get("pinned", False))

    # ------------------------------------------------------------------ из ядра
    @_main
    def push(self, obj: dict) -> None:
        self.overlay.push(obj)

    @_main
    def init(self, **kw) -> None:
        self.overlay.push({"type": "init", "avatar": (config.SELF / "portrait.jpg").as_uri(),
                           "avatars": avatar.uris(config.SELF / "portrait.jpg", 2),
                           "colors": self.colors, "tray_x": 193, **kw})
        self.overlay.push({"type": "view", "view": self.view if self.view != "hidden" else "hidden",
                           "pinned": self.pinned})

    @_main
    def set_tray(self, **kw) -> None:
        self.tray.update(**kw)

    @_main
    def set_outputs(self, outs: list[dict]) -> None:
        prev_names = {o["name"] for o in self.outputs}
        self.outputs = outs
        known = {o["name"] for o in outs}
        if self.monitor_name and self.monitor_name not in known and self.view != "hidden":
            # монитор исчез (сон, отключение) — убрать окно, чтобы не висело в никуда
            self._close(animated=False)
            return
        if known != prev_names:                   # монитор подключили/сняли — ловушки заново
            self._sync_catchers()

    @_main
    def show_bubble(self, monitor: str, text: str, ts: float, count: int) -> None:
        if self.view in ("chat", "fan"):
            return                          # окно открыто — сообщение и так в ленте
        mon = self._gdk_monitor(monitor)
        if mon is None:
            return
        self.monitor_name = monitor
        self.overlay.show_on(mon)
        self.overlay.set_keyboard("none")
        self.overlay.push({"type": "bubble", "text": text, "ts": ts, "count": count})
        self._set_view("bubble")

    @_main
    def collapse_bubble(self) -> None:
        if self.view == "bubble":
            self._close()

    @_main
    def hide_bubble_if_recorded(self) -> None:
        """Началась запись экрана ноутбука — убрать с него пузырь (сообщение останется
        непрочитанным, счётчик в трее)."""
        if self.view == "bubble" and (self.monitor_name or "").startswith("eDP"):
            self._close(animated=False)

    @_main
    def command(self, op: str) -> None:
        if op == "toggle":
            self.toggle_chat()
        elif op == "open":
            self._open_chat(self._active_name())
        elif op == "fan":
            self.toggle_fan()
        elif op == "close":
            self._close()

    @_main
    def hide_for_capture(self) -> None:
        self.capture_restore = self.view
        self.overlay.hide()
        self._tell_core_view("hidden")          # и ловушки уберутся — slurp нужны клики

    @_main
    def restore_after_capture(self) -> None:
        if self.capture_restore == "chat":
            self._open_chat(self.monitor_name)
        self.capture_restore = None

    @_main
    def quit(self) -> None:
        if self.mainloop is not None:
            self.mainloop.quit()

    # ------------------------------------------------------------------ трей и клавиша
    def toggle_fan(self, x: int | None = None, y: int | None = None) -> None:
        if self.view in ("fan", "chat"):
            self._close()
            return
        name = self._click_monitor(x, y)
        mon = self._gdk_monitor(name)
        self.monitor_name = name
        self.overlay.show_on(mon)
        self.overlay.set_keyboard("exclusive")
        self._set_view("fan")

    def toggle_chat(self, x: int | None = None, y: int | None = None) -> None:
        if self.view == "chat":
            self._close()
            return
        self._open_chat(self._click_monitor(x, y))

    def _click_monitor(self, x: int | None, y: int | None) -> str | None:
        """Монитор, где кликнули по трею. waybar передаёт глобальные координаты клика
        (x_root + x_global бара), так что монитор известен точно, без «активного монитора»
        dwl, который после клика на другом мониторе бывает устаревшим."""
        name = monitor_at(self.outputs, x, y)
        if name:
            log.info("трей: клик (%s, %s) → %s", x, y, name)
            return name
        return self._active_name()

    def _open_chat(self, name: str | None) -> None:
        mon = self._gdk_monitor(name)
        self.monitor_name = name
        self.overlay.show_on(mon)
        self.overlay.set_keyboard("on_demand" if self.pinned else "exclusive")
        self._set_view("chat")
        self.overlay.push({"type": "focus_input"})

    def _set_view(self, view: str) -> None:
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        self.music.set_active(view == "chat")     # свежее состояние плеера — до показа чата
        self.overlay.push({"type": "view", "view": view, "pinned": self.pinned})
        self._tell_core_view(view)

    def _tell_core_view(self, view: str) -> None:
        self.view = view
        self.music.set_active(view == "chat")
        self._sync_catchers()
        if self.core:
            self.core.submit(self.core.on_ui({"cmd": "view", "view": view}))

    def _sync_catchers(self) -> None:
        """Ловушки нужны, пока открыт всплывающий вид (веер или незакреплённый чат): клик
        на любом другом мониторе закрывает его, как клик мимо на своём."""
        popup = self.view == "fan" or (self.view == "chat" and not self.pinned)
        want = set()
        if popup and self.overlay.visible:
            want = {o["name"] for o in self.outputs if o["name"] != self.monitor_name}
        for name in list(self.catchers):
            if name not in {o["name"] for o in self.outputs}:
                self.catchers.pop(name).destroy()       # монитор пропал
            elif name not in want:
                self.catchers[name].hide()
        for name in want:
            mon = self._gdk_monitor(name)
            if mon is None:
                continue
            c = self.catchers.get(name)
            if c is None:
                c = self.catchers[name] = Catcher(self._caught)
            c.show_on(mon)

    def _caught(self) -> None:
        log.info("клик на другом мониторе — закрываю «%s» на %s", self.view, self.monitor_name)
        self._close()

    def _close(self, animated: bool = True) -> None:
        if self.view == "hidden":
            return
        self._tell_core_view("hidden")
        self.overlay.set_keyboard("none")
        if not animated:
            self.overlay.push({"type": "view", "view": "hidden", "pinned": self.pinned})
            self.overlay.hide()
            return
        self.overlay.push({"type": "close"})
        # если окно не ответило «hidden» (страница зависла) — убрать всё равно
        self._hide_timer = GLib.timeout_add(700, self._force_hide)

    def _force_hide(self) -> bool:
        self._hide_timer = 0
        if self.view == "hidden":
            self.overlay.hide()
        return False

    # ------------------------------------------------------------------ из окна (JS)
    def _on_js(self, msg: dict) -> None:
        c = msg.get("cmd")
        if c in ("open_chat", "close", "hidden", "bubble_click", "toggle_pin"):
            log.info("окно: %s (вид «%s», монитор %s)", c, self.view, self.monitor_name)
        if c == "ready":
            self.music.reset()
            if self.core:
                self.core.ui_ready()
            return
        if c == "music":
            self.music.command(msg.get("op"))
            return
        if c == "input_rects":
            self.overlay.set_input(msg.get("rects"), bool(msg.get("full")))
            return
        if c == "hidden":
            if self.view == "hidden":
                if self._hide_timer:
                    GLib.source_remove(self._hide_timer)
                    self._hide_timer = 0
                self.overlay.hide()
            return
        if c == "close":
            self._close()
            return
        if c == "open_chat":
            self._open_chat(self.monitor_name or self._active_name())
            return
        if c == "bubble_click":
            self._open_chat(self.monitor_name)
            return
        if c == "toggle_pin":
            self.pinned = not self.pinned
            if self.core:
                self.core.store.set("pinned", self.pinned)
            if self.view == "chat":
                self.overlay.set_keyboard("on_demand" if self.pinned else "exclusive")
                self.overlay.push({"type": "view", "view": "chat", "pinned": self.pinned})
            self._sync_catchers()
            return
        if c == "set_mode":
            if self.core:
                self.core.submit(self.core.on_ui(msg))
            GLib.timeout_add(260, lambda: (self._close(), False)[1])
            return
        if c == "attach_pick":
            self._pick_files(msg.get("token"))
            return
        if c == "open_file":
            self._xdg_open(str(msg.get("path", "")))
            return
        if c == "open_link":
            url = str(msg.get("url", ""))
            if url.startswith(("http://", "https://", "mailto:")):
                self._xdg_open(url)
            return
        if c == "copy":
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(str(msg.get("text", "")), -1)
            cb.store()
            return
        if self.core:
            self.core.submit(self.core.on_ui(msg))

    def _xdg_open(self, target: str) -> None:
        if not target:
            return
        if not self.pinned and self.view == "chat":
            self._close()
        try:
            subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log.warning("xdg-open: %s", e)

    def _pick_files(self, token) -> None:
        if self._picking_files:
            return
        self._picking_files = True
        # Освобождаем клавиатуру и убираем ловушки кликов на остальных мониторах.
        # Окно портала (в dwl это Yazi в Kitty) ниже нашего слоя даже в плавающем режиме.
        restore = self.view
        self.overlay.hide()
        self._tell_core_view("hidden")

        def on_response(paths, error):
            self._picking_files = False
            if restore in ("chat", "fan"):
                name = self.monitor_name
                if not any(o["name"] == name for o in self.outputs):
                    name = self._active_name()
                self._open_chat(name)
            if paths and self.core:
                self.core.submit(self.core.on_ui({"cmd": "attach_paths", "token": token, "paths": paths}))
            else:
                self.overlay.push({"type": "attachment", "token": token, "att": None, "error": error})

        file_chooser.open_files(on_response)

    # ------------------------------------------------------------------ мониторы
    def _active_name(self) -> str | None:
        a = next((o["name"] for o in self.outputs if o["active"]), None)
        return a or (self.outputs[0]["name"] if self.outputs else None)

    def _gdk_monitor(self, name: str | None):
        disp = Gdk.Display.get_default()
        out = next((o for o in self.outputs if o["name"] == name), None)
        if disp is None or out is None:
            return None
        for i in range(disp.get_n_monitors()):
            m = disp.get_monitor(i)
            g = m.get_geometry()
            if g.x == out["x"] and g.y == out["y"]:
                return m
        return None

    # ------------------------------------------------------------------ цвета pywal
    def _load_colors(self) -> dict:
        try:
            d = json.loads(WAL.read_text("utf-8"))
            c = dict(d.get("colors", {}))
            c.update(d.get("special", {}))
            return c
        except (OSError, ValueError):
            return {}

    def _watch_wal(self) -> None:
        try:
            f = Gio.File.new_for_path(str(WAL))
            self._wal_mon = f.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
            self._wal_mon.connect("changed", self._on_wal)
        except GLib.Error as e:
            log.warning("не слежу за цветами pywal: %s", e.message)

    def _on_wal(self, *_a) -> None:
        GLib.timeout_add(400, self._reload_colors)

    def _reload_colors(self) -> bool:
        c = self._load_colors()
        if c and c != self.colors:
            self.colors = c
            self.overlay.push({"type": "colors", "colors": c})
            self.tray.update(colors=c)
            log.info("цвета обновлены (новые обои)")
        return False

    # ------------------------------------------------------------------ сон системы
    def _watch_logind(self) -> None:
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager",
                                 "PrepareForSleep", "/org/freedesktop/login1", None,
                                 Gio.DBusSignalFlags.NONE, self._on_sleep)
            self._sysbus = bus
        except GLib.Error as e:
            log.warning("не слежу за сном системы: %s", e.message)
            return
        # Блокировка экрана: сигналы Lock/Unlock сессии и свойство LockedHint (его ставит
        # программа блокировки). Демон — сервис systemd --user, своей сессии у него нет,
        # поэтому слушаем все сессии и берём только сессии своего пользователя.
        try:
            for sig in ("Lock", "Unlock"):
                bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Session",
                                     sig, None, None, Gio.DBusSignalFlags.NONE, self._on_lock_sig)
            bus.signal_subscribe("org.freedesktop.login1", "org.freedesktop.DBus.Properties",
                                 "PropertiesChanged", None, "org.freedesktop.login1.Session",
                                 Gio.DBusSignalFlags.NONE, self._on_session_props)
        except GLib.Error as e:
            log.warning("не слежу за блокировкой экрана: %s", e.message)

    def _own_session(self, path: str) -> bool:
        try:
            v = self._sysbus.call_sync("org.freedesktop.login1", path,
                                       "org.freedesktop.DBus.Properties", "Get",
                                       GLib.Variant("(ss)", ("org.freedesktop.login1.Session", "User")),
                                       GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 2000, None)
            return int(v.unpack()[0][0]) == os.getuid()
        except (GLib.Error, TypeError, ValueError, IndexError) as e:
            log.debug("сессия %s: %s", path, e)
            return False

    def locked_hint(self) -> bool | None:
        """Заблокирована ли сейчас хоть одна сессия хозяина (LockedHint). None — не знаю.
        Зовётся из потока ядра: GDBus потокобезопасен."""
        bus = getattr(self, "_sysbus", None)
        if bus is None:
            return None
        try:
            r = bus.call_sync("org.freedesktop.login1", "/org/freedesktop/login1",
                              "org.freedesktop.login1.Manager", "ListSessions", None, None,
                              Gio.DBusCallFlags.NONE, 2000, None)
            locked = False
            for sid, uid, _user, _seat, path in r.unpack()[0]:
                if int(uid) != os.getuid():
                    continue
                v = bus.call_sync("org.freedesktop.login1", path,
                                  "org.freedesktop.DBus.Properties", "Get",
                                  GLib.Variant("(ss)", ("org.freedesktop.login1.Session",
                                                        "LockedHint")),
                                  GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 2000, None)
                locked = locked or bool(v.unpack()[0])
            return locked
        except (GLib.Error, TypeError, ValueError) as e:
            log.debug("LockedHint: %s", e)
            return None

    def _tell_lock(self, locked: bool) -> None:
        if self.core:
            core = self.core
            core.loop.call_soon_threadsafe(core.on_lock, locked)

    def _on_lock_sig(self, _conn, _sender, path, _iface, sig, _params) -> None:
        if self._own_session(path):
            self._tell_lock(sig == "Lock")

    def _on_session_props(self, _conn, _sender, path, _iface, _sig, params) -> None:
        try:
            _iface_name, changed, _inv = params.unpack()
        except (TypeError, ValueError):
            return
        if "LockedHint" in changed and self._own_session(path):
            self._tell_lock(bool(changed["LockedHint"]))

    def _on_sleep(self, _conn, _sender, _path, _iface, _sig, params) -> None:
        going = bool(params.unpack()[0])
        if going:
            self._close(animated=False)
        if self.core:
            core = self.core
            core.loop.call_soon_threadsafe(core.on_system_sleep, going)
