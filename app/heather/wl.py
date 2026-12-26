"""Органы чувств из Wayland — без скриншотов и без токенов.

  dwl-ipc v2         — какой монитор активен, заголовок и app-id окна в фокусе на каждом,
                       есть ли там полноэкранное окно (патч ipc в твоём dwl);
  xdg-output         — имя выхода (DP-2, eDP-1…) и его место на общем холсте;
  ext-idle-notify v1 — простой клавиатуры и мыши. Учитывает idle-inhibit: пока mpv играет
                       фильм, простоя нет — ты не «ушёл».

Работает в потоке asyncio: дескриптор Wayland отдаётся loop.add_reader. Отдельное
подключение к композитору, независимое от GTK.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from pywayland.client import Display

from .protocols.gen.dwl_ipc_unstable_v2 import ZdwlIpcManagerV2
from .protocols.gen.ext_idle_notify_v1 import ExtIdleNotifierV1
from .protocols.gen.wayland import WlOutput, WlSeat
from .protocols.gen.xdg_output_unstable_v1 import ZxdgOutputManagerV1

log = logging.getLogger("heather.wl")

PROBE_MS = 15_000


@dataclass
class Output:
    gid: int                      # имя глобала в реестре
    name: str = ""                # DP-2, eDP-1, HDMI-A-2
    description: str = ""
    make: str = ""
    model: str = ""
    x: int = 0                    # логическая позиция (xdg-output)
    y: int = 0
    width: int = 0
    height: int = 0
    active: bool = False          # selmon в dwl
    fullscreen: bool = False      # окно в фокусе на этом мониторе — полноэкранное
    title: str = ""
    appid: str = ""
    proxies: list = field(default_factory=list)

    def public(self) -> dict:
        return {k: getattr(self, k) for k in (
            "name", "description", "make", "model", "x", "y", "width", "height",
            "active", "fullscreen", "title", "appid")}


class WaylandSenses:
    """on_outputs(list[dict]) — любое изменение мониторов/окон (после frame);
    on_idle(kind, idle: bool) — kind = 'away' или 'deep'."""

    def __init__(self, loop, on_outputs: Callable, on_idle: Callable,
                 away_minutes: float, deep_hours: float):
        self.loop = loop
        self.on_outputs = on_outputs
        self.on_idle = on_idle
        self.away_ms = int(away_minutes * 60_000)
        self.deep_ms = int(deep_hours * 3_600_000)
        self.display: Display | None = None
        self.outputs: dict[int, Output] = {}
        self.ipc = None
        self.xdg = None
        self.seat = None
        self.notifier = None
        self.idle_notes: list = []
        self._fd = None
        self._pending_globals: list = []

    # --- подключение ---
    def start(self) -> None:
        d = Display()
        d.connect()
        self.display = d
        reg = d.get_registry()
        reg.dispatcher["global"] = self._on_global
        reg.dispatcher["global_remove"] = self._on_global_remove
        self.registry = reg
        d.roundtrip()      # глобалы
        d.roundtrip()      # имена и позиции выходов
        self._setup_idle()
        d.flush()
        self._fd = d.get_fd()
        self.loop.add_reader(self._fd, self._readable)
        self._emit()

    def stop(self) -> None:
        if self._fd is not None:
            try:
                self.loop.remove_reader(self._fd)
            except Exception:
                pass
            self._fd = None
        if self.display is not None:
            try:
                self.display.disconnect()
            except Exception:
                pass
            self.display = None

    def _readable(self) -> None:
        d = self.display
        if d is None:
            return
        try:
            if d.dispatch(block=True) == -1:
                raise OSError("dispatch вернул -1")
            d.flush()
        except Exception as e:      # ядро переподключится; если dwl правда ушёл — завершится
            log.error("потеряна связь с Wayland: %s", e)
            self.stop()
            self.loop.call_soon(self.on_idle, "lost", True)

    # --- реестр ---
    def _on_global(self, registry, gid, interface, version):
        if interface == "zdwl_ipc_manager_v2":
            self.ipc = registry.bind(gid, ZdwlIpcManagerV2, min(version, 2))
            for o in self.outputs.values():
                self._attach_ipc(o)
        elif interface == "zxdg_output_manager_v1":
            self.xdg = registry.bind(gid, ZxdgOutputManagerV1, min(version, 3))
            for o in self.outputs.values():
                self._attach_xdg(o)
        elif interface == "wl_seat" and self.seat is None:
            self.seat = registry.bind(gid, WlSeat, min(version, 7))
        elif interface == "ext_idle_notifier_v1":
            self.notifier_version = min(version, 2)
            self.notifier = registry.bind(gid, ExtIdleNotifierV1, self.notifier_version)
        elif interface == "wl_output":
            out = Output(gid=gid)
            wo = registry.bind(gid, WlOutput, min(version, 4))
            out.proxies.append(wo)
            out.wl = wo  # type: ignore[attr-defined]

            def on_name(_p, name, o=out):
                o.name = name

            def on_description(_p, desc, o=out):
                o.description = desc

            def on_geometry(_p, x, y, pw, ph, subpixel, make, model, transform, o=out):
                o.make, o.model = make, model

            def on_done(_p, o=out):
                self._emit()

            wo.dispatcher["name"] = on_name
            wo.dispatcher["description"] = on_description
            wo.dispatcher["geometry"] = on_geometry
            wo.dispatcher["done"] = on_done
            self.outputs[gid] = out
            if self.xdg is not None:
                self._attach_xdg(out)
            if self.ipc is not None:
                self._attach_ipc(out)
            if self.display is not None:
                self.display.flush()

    def _on_global_remove(self, registry, gid):
        out = self.outputs.pop(gid, None)
        if out is None:
            return
        out.proxies.clear()
        log.info("монитор отключён: %s", out.name or gid)
        self._emit()

    def _attach_xdg(self, out: Output) -> None:
        xo = self.xdg.get_xdg_output(out.wl)  # type: ignore[attr-defined,union-attr]
        out.proxies.append(xo)

        def on_pos(_p, x, y, o=out):
            o.x, o.y = x, y

        def on_size(_p, w, h, o=out):
            o.width, o.height = w, h

        def on_name(_p, name, o=out):
            o.name = o.name or name

        xo.dispatcher["logical_position"] = on_pos
        xo.dispatcher["logical_size"] = on_size
        xo.dispatcher["name"] = on_name
        xo.dispatcher["done"] = lambda _p: self._emit()

    def _attach_ipc(self, out: Output) -> None:
        io = self.ipc.get_output(out.wl)  # type: ignore[attr-defined,union-attr]
        out.proxies.append(io)

        def on_active(_p, active, o=out):
            o.active = bool(active)

        def on_fullscreen(_p, fs, o=out):
            o.fullscreen = bool(fs)

        def on_title(_p, title, o=out):
            o.title = title

        def on_appid(_p, appid, o=out):
            o.appid = appid

        for ev, fn in (("active", on_active), ("fullscreen", on_fullscreen),
                       ("title", on_title), ("appid", on_appid)):
            io.dispatcher[ev] = fn
        for ev in ("toggle_visibility", "tag", "layout", "layout_symbol", "floating",
                   "focused_geometry"):
            io.dispatcher[ev] = lambda *a: None
        io.dispatcher["frame"] = lambda _p: self._emit()

    # --- простой ---
    def _setup_idle(self) -> None:
        if self.notifier is None or self.seat is None:
            log.warning("нет ext-idle-notify — простой не отслеживается")
            return
        for kind, ms in (("away", self.away_ms), ("deep", self.deep_ms)):
            n = self.notifier.get_idle_notification(ms, self.seat)
            n.dispatcher["idled"] = lambda _p, k=kind: self.on_idle(k, True)
            n.dispatcher["resumed"] = lambda _p, k=kind: self.on_idle(k, False)
            self.idle_notes.append(n)
        # Чистый простой ввода для присмотра за домом (homewatch.py): «input» — клавиатуру и
        # мышь не трогали away_minutes, «probe» — 15 с (следующий ввод после такой паузы значит
        # «хозяин вернулся»). На v2 фильм и музыка этот простой не сбрасывают: они не доказывают,
        # что он рядом, — это решает камера. На v1 такого запроса нет — берём обычный простой.
        make = (self.notifier.get_input_idle_notification
                if getattr(self, "notifier_version", 1) >= 2 else self.notifier.get_idle_notification)
        for kind, ms in (("input", self.away_ms), ("probe", PROBE_MS)):
            n = make(ms, self.seat)
            n.dispatcher["idled"] = lambda _p, k=kind: self.on_idle(k, True)
            n.dispatcher["resumed"] = lambda _p, k=kind: self.on_idle(k, False)
            self.idle_notes.append(n)

    def set_idle_timeouts(self, away_minutes: float, deep_hours: float) -> None:
        self.away_ms = int(away_minutes * 60_000)
        self.deep_ms = int(deep_hours * 3_600_000)
        for n in self.idle_notes:
            try:
                n.destroy()
            except Exception:
                pass
        self.idle_notes.clear()
        self._setup_idle()
        if self.display is not None:
            self.display.flush()

    # --- наружу ---
    def snapshot(self) -> list[dict]:
        return sorted((o.public() for o in self.outputs.values()), key=lambda d: (d["x"], d["y"]))

    def _emit(self) -> None:
        try:
            self.on_outputs(self.snapshot())
        except Exception:
            log.exception("on_outputs упал")
