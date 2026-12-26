"""Соединение с композитором (dwl): мониторы, окна, фокус, виртуальные мышь и клавиатура.

Один объект Way — одно соединение. События обрабатывает pump(): она же читает сокет, так
что всё живёт в одном потоке — без гонок между нашими запросами и ответами композитора.

Что здесь есть:
  * мониторы: имя, место и размер на общем холсте, масштаб, активность и что в фокусе
    (dwl-ipc v2), геометрия окна в фокусе (тоже dwl-ipc);
  * окна: список всех окон (ext-foreign-toplevel-list): app_id, заголовок, идентификатор;
  * виртуальная мышь (wlr-virtual-pointer v2) и клавиатура (virtual-keyboard v1);
  * раскладка сиденья: keymap, который композитор прислал нашему wl_keyboard, — по нему
    xkb.py строит таблицу «символ → клавиша».

Обёртки протоколов сгенерированы pywayland.scanner из protocols/xml в protocols/gen.
"""

from __future__ import annotations

import os
import select
import time
from dataclasses import dataclass, field

from pywayland.client import Display
from pywayland.protocol.wayland import WlOutput, WlSeat
from pywayland.protocol.xdg_output_unstable_v1 import ZxdgOutputManagerV1

from protocols.gen.dwl_ipc_unstable_v2 import ZdwlIpcManagerV2
from protocols.gen.ext_foreign_toplevel_list_v1 import ExtForeignToplevelListV1
from protocols.gen.virtual_keyboard_unstable_v1 import ZwpVirtualKeyboardManagerV1
from protocols.gen.wlr_virtual_pointer_unstable_v1 import ZwlrVirtualPointerManagerV1

BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
PRESSED, RELEASED = 1, 0
AXIS_VSCROLL, AXIS_HSCROLL = 0, 1
XKB_V1 = 1                                # формат keymap: текст xkb_keymap


class WaylandError(Exception):
    """Композитора нет или соединение с ним порвалось."""


@dataclass
class Monitor:
    name: str = ""                 # DP-2, eDP-1, HDMI-A-2
    x: int = 0                     # место на общем холсте (логические пиксели)
    y: int = 0
    width: int = 0                 # логический размер (с учётом масштаба и поворота)
    height: int = 0
    scale: float = 1.0
    transform: int = 0
    mode: tuple[int, int] | None = None      # режим выхода: ширина, высота (до поворота)
    active: bool = False           # на этом мониторе сейчас фокус
    fullscreen: bool = False       # окно в фокусе — полноэкранное
    floating: bool = False
    appid: str = ""                # окно в фокусе на этом мониторе
    title: str = ""
    geom: tuple[int, int, int, int] | None = None   # его геометрия: x, y, ширина, высота
    wo: object = field(default=None, repr=False, compare=False)   # wl_output

    def public(self) -> dict:
        return {"name": self.name, "x": self.x, "y": self.y, "width": self.width,
                "height": self.height, "scale": self.scale, "active": self.active,
                "fullscreen": self.fullscreen, "floating": self.floating, "appid": self.appid,
                "title": self.title, "geom": list(self.geom) if self.geom else None}


@dataclass
class Toplevel:
    identifier: str = ""
    app_id: str = ""
    title: str = ""
    seen: float = field(default_factory=time.time)   # когда окно появилось у нас (unix)

    def public(self) -> dict:
        return {"identifier": self.identifier, "app_id": self.app_id, "title": self.title,
                "seen": round(self.seen, 3)}


class Way:
    def __init__(self) -> None:
        self.display: Display | None = None
        self.fd = -1
        self.monitors: dict[int, Monitor] = {}       # имя глобала wl_output → монитор
        self.toplevels: list[Toplevel] = []
        self.frames = 0                       # сколько раз dwl-ipc прислал «кадр» состояния
        self.keymap: bytes | None = None      # раскладка сиденья (последний присланный keymap)
        self.pointer = None
        self.keyboard = None
        self._proxies: list = []              # всё созданное: гасим по одному при закрытии
        self._toplevels: dict[int, Toplevel] = {}
        self._seat = self._xdg = self._ipc = self._ptr_manager = self._kb_manager = None

    # ------------------------------------------------------------------ соединение
    def connect(self) -> None:
        if self.display is not None:
            return
        try:
            d = Display()
            d.connect()
        except Exception as e:  # noqa: BLE001 — без Wayland модуль просто не работает
            raise WaylandError(f"не подключилась к Wayland ({e})") from e
        self.display, self.fd = d, d.get_fd()
        try:
            reg = self._keep(d.get_registry())
            reg.dispatcher["global"] = self._on_global
            d.roundtrip()
            d.roundtrip()
            d.flush()
        except Exception as e:  # noqa: BLE001
            self.close()
            raise WaylandError(f"Wayland не ответил ({e})") from e

    def close(self) -> None:
        for p in reversed(self._proxies):
            try:
                if not p.destroyed:
                    p.destroy()
            except Exception:  # noqa: BLE001
                pass
        self._proxies = []
        self._toplevels = {}
        self.pointer = self.keyboard = None
        self._seat = self._xdg = self._ipc = self._ptr_manager = self._kb_manager = None
        if self.display is not None:
            try:
                self.display.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.display = None
        self.fd = -1
        self.monitors = {}
        self.toplevels = []

    def _keep(self, proxy):
        self._proxies.append(proxy)
        return proxy

    @property
    def alive(self) -> bool:
        return self.display is not None

    def flush(self) -> None:
        if self.display is not None:
            self.display.flush()

    # ------------------------------------------------------------------ события
    def pump(self, timeout: float | None = 0.0) -> int:
        """Обработать события: ждущие в очереди — сразу, новые — не дольше timeout секунд
        (None — ждать первого события без предела). Возвращает, сколько событий обработано.
        Порвалась связь — WaylandError (соединение уже закрыто)."""
        d = self.display
        if d is None:
            raise WaylandError("нет соединения с Wayland")
        n = 0
        end = None if timeout is None else time.monotonic() + max(0.0, timeout)
        try:
            while True:
                n += d.dispatch(block=False)
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    break
                r, _, _ = select.select([self.fd], [], [], left)
                if not r:
                    break
                d.read()
            d.flush()
        except Exception as e:  # noqa: BLE001
            self.close()
            raise WaylandError(f"связь с Wayland потеряна ({e})") from e
        return n

    def roundtrip(self) -> None:
        try:
            assert self.display is not None
            self.display.roundtrip()
            self.display.flush()
        except Exception as e:  # noqa: BLE001
            self.close()
            raise WaylandError(f"связь с Wayland потеряна ({e})") from e

    def wait_frame(self, after: int, timeout: float) -> bool:
        """Дождаться «кадра» dwl-ipc номером больше after (композитор обработал наш ввод и
        прислал новое состояние). False — не дождались."""
        end = time.monotonic() + timeout
        while self.frames <= after:
            left = end - time.monotonic()
            if left <= 0:
                return False
            self.pump(left)
        return True

    # ------------------------------------------------------------------ реестр
    def _on_global(self, registry, name, interface, version):
        if interface == "wl_output":
            out = Monitor()
            self.monitors[name] = out
            wo = self._keep(registry.bind(name, WlOutput, min(version, 4)))
            out.wo = wo

            def on_name(_p, value, o=out):
                o.name = value

            def on_scale(_p, value, o=out):
                o.scale = value

            def on_geometry(_p, _x, _y, _pw, _ph, _sub, _make, _model, transform, o=out):
                o.transform = transform

            def on_mode(_p, flags, w, h, _refresh, o=out):
                if flags & 1:                       # текущий режим
                    o.mode = (w, h)

            wo.dispatcher["name"] = on_name
            wo.dispatcher["scale"] = on_scale
            wo.dispatcher["geometry"] = on_geometry
            wo.dispatcher["mode"] = on_mode
            wo.dispatcher["done"] = lambda *_a: None
            if self._xdg is not None:
                self._attach_xdg(out)
            if self._ipc is not None:
                self._attach_ipc(out)
        elif interface == "zxdg_output_manager_v1" and self._xdg is None:
            self._xdg = self._keep(registry.bind(name, ZxdgOutputManagerV1, min(version, 3)))
            for out in self.monitors.values():
                self._attach_xdg(out)
        elif interface == "zdwl_ipc_manager_v2" and self._ipc is None:
            self._ipc = self._keep(registry.bind(name, ZdwlIpcManagerV2, min(version, 2)))
            for out in self.monitors.values():
                self._attach_ipc(out)
        elif interface == "ext_foreign_toplevel_list_v1":
            tl = self._keep(registry.bind(name, ExtForeignToplevelListV1, 1))
            tl.dispatcher["toplevel"] = self._on_toplevel
            tl.dispatcher["finished"] = lambda *_a: None
        elif interface == "wl_seat" and self._seat is None:
            self._seat = self._keep(registry.bind(name, WlSeat, min(version, 9)))
            self._seat.dispatcher["capabilities"] = lambda *_a: None
            self._seat.dispatcher["name"] = lambda *_a: None
            kb = self._keep(self._seat.get_keyboard())
            kb.dispatcher["keymap"] = self._on_keymap
            for ev in ("enter", "leave", "key", "modifiers", "repeat_info"):
                kb.dispatcher[ev] = lambda *_a: None
        elif interface == "zwlr_virtual_pointer_manager_v1" and self._ptr_manager is None:
            self._ptr_manager = self._keep(
                registry.bind(name, ZwlrVirtualPointerManagerV1, min(version, 2)))
        elif interface == "zwp_virtual_keyboard_manager_v1" and self._kb_manager is None:
            self._kb_manager = self._keep(registry.bind(name, ZwpVirtualKeyboardManagerV1, 1))

    def _attach_xdg(self, out: Monitor) -> None:
        xo = self._keep(self._xdg.get_xdg_output(out.wo))

        def on_pos(_p, x, y, o=out):
            o.x, o.y = x, y

        def on_size(_p, w, h, o=out):
            o.width, o.height = w, h

        xo.dispatcher["logical_position"] = on_pos
        xo.dispatcher["logical_size"] = on_size
        for ev in ("name", "description", "done"):
            xo.dispatcher[ev] = lambda *_a: None

    def _attach_ipc(self, out: Monitor) -> None:
        io = self._keep(self._ipc.get_output(out.wo))

        def setter(key, conv, o=out):
            def fn(_p, value):
                setattr(o, key, conv(value))
            return fn

        def on_geom(_p, x, y, w, h, o=out):
            o.geom = (x, y, w, h) if (w or h) else None

        def on_frame(_p):
            self.frames += 1

        io.dispatcher["active"] = setter("active", bool)
        io.dispatcher["fullscreen"] = setter("fullscreen", bool)
        io.dispatcher["floating"] = setter("floating", bool)
        io.dispatcher["appid"] = setter("appid", str)
        io.dispatcher["title"] = setter("title", str)
        io.dispatcher["focused_geometry"] = on_geom
        io.dispatcher["frame"] = on_frame
        for ev in ("toggle_visibility", "tag", "layout", "layout_symbol"):
            io.dispatcher[ev] = lambda *_a: None

    def _on_toplevel(self, _list, handle) -> None:
        top = Toplevel()
        self._keep(handle)
        self._toplevels[id(handle)] = top
        self.toplevels.append(top)

        def put(key, t=top):
            def fn(_p, value):
                setattr(t, key, str(value))
            return fn

        def on_closed(_p, t=top):
            if t in self.toplevels:
                self.toplevels.remove(t)

        handle.dispatcher["identifier"] = put("identifier")
        handle.dispatcher["app_id"] = put("app_id")
        handle.dispatcher["title"] = put("title")
        handle.dispatcher["done"] = lambda *_a: None
        handle.dispatcher["closed"] = on_closed

    def _on_keymap(self, _p, _fmt, fd, size) -> None:
        try:
            self.keymap = os.read(fd, size)
        except OSError:
            self.keymap = None
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------ что видно
    def snapshot(self) -> list[dict]:
        return sorted((m.public() for m in self.monitors.values()), key=lambda p: (p["x"], p["y"]))

    def active(self) -> Monitor | None:
        """Монитор с фокусом (на нём — окно, которому уходят клавиши)."""
        for m in self.monitors.values():
            if m.active:
                return m
        return None

    def windows(self) -> list[dict]:
        return [t.public() for t in self.toplevels]

    def canvas(self) -> tuple[int, int, int, int]:
        """Охват всех мониторов на общем холсте: x, y, ширина, высота."""
        ms = [m for m in self.monitors.values() if m.width and m.height]
        if not ms:
            return 0, 0, 0, 0
        x0 = min(m.x for m in ms)
        y0 = min(m.y for m in ms)
        return x0, y0, max(m.x + m.width for m in ms) - x0, max(m.y + m.height for m in ms) - y0

    def monitor_at(self, x: float, y: float) -> Monitor | None:
        """Монитор, на котором лежит точка холста."""
        for m in self.monitors.values():
            if m.width and m.height and m.x <= x < m.x + m.width and m.y <= y < m.y + m.height:
                return m
        return None

    # ------------------------------------------------------------------ виртуальные устройства
    def ensure_pointer(self):
        if self.pointer is not None and not self.pointer.destroyed:
            return self.pointer
        if self._ptr_manager is None:
            raise WaylandError("композитор не даёт виртуальную мышь (нет wlr-virtual-pointer)")
        self.pointer = self._keep(self._ptr_manager.create_virtual_pointer(None))
        return self.pointer

    def ensure_keyboard(self):
        if self.keyboard is not None and not self.keyboard.destroyed:
            return self.keyboard
        if self._kb_manager is None or self._seat is None:
            raise WaylandError("композитор не даёт виртуальную клавиатуру (нет virtual-keyboard)")
        self.keyboard = self._keep(self._kb_manager.create_virtual_keyboard(self._seat))
        return self.keyboard

    def set_keymap(self, text: str) -> None:
        """Своя раскладка для виртуальной клавиатуры (текст xkb_keymap) через memfd."""
        kb = self.ensure_keyboard()
        data = text.encode("utf-8")
        fd = os.memfd_create("heather-keymap", 0)
        try:
            os.write(fd, data)
            kb.keymap(XKB_V1, fd, len(data))
            self.pump(0)
        finally:
            os.close(fd)

    def move(self, x: float, y: float) -> None:
        """Курсор в точку холста (логические пиксели)."""
        _x, _y, w, h = self.canvas()
        if not (w and h):
            raise WaylandError("не знаю размер экрана: мониторы не ответили")
        x = min(max(x, _x), _x + w - 1)
        y = min(max(y, _y), _y + h - 1)
        p = self.ensure_pointer()
        p.motion_absolute(_now_ms(), int(x - _x), int(y - _y), w, h)
        p.frame()

    def move_by(self, dx: float, dy: float) -> None:
        p = self.ensure_pointer()
        p.motion(_now_ms(), float(dx), float(dy))
        p.frame()

    def button(self, btn: int, state: int) -> None:
        p = self.ensure_pointer()
        p.button(_now_ms(), btn, state)
        p.frame()

    def scroll(self, clicks: float, horizontal: bool = False) -> None:
        """Колесо мыши: столько «щелчков» (вниз/вправо — положительные), как у настоящего колеса:
        дискретный шаг и такое же плавное значение (15 на щелчок)."""
        p = self.ensure_pointer()
        axis = AXIS_HSCROLL if horizontal else AXIS_VSCROLL
        p.axis_discrete(_now_ms(), axis, 15.0 * clicks, int(clicks))
        p.axis(_now_ms(), axis, 15.0 * clicks)
        p.frame()

    def key(self, code: int, state: int) -> None:
        self.ensure_keyboard().key(_now_ms(), int(code), int(state))

    def modifiers(self, depressed: int = 0, latched: int = 0, locked: int = 0,
                  group: int = 0) -> None:
        self.ensure_keyboard().modifiers(depressed, latched, locked, group)


_T0 = time.monotonic()


def _now_ms() -> int:
    return int((time.monotonic() - _T0) * 1000) & 0x7FFFFFFF
