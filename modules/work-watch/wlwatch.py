"""Окна и простой из Wayland (dwl).

  dwl-ipc v2         — на каждом мониторе: активен ли он (selmon), app_id и заголовок окна
                       в фокусе, полноэкранное ли оно;
  wl_output v4       — имя монитора (DP-2, eDP-1, HDMI-A-2);
  ext-idle-notify v1 — простой клавиатуры и мыши (BREAK_SEC). Учитывает idle-inhibit:
                       пока плеер показывает фильм, простоя нет.

Без скриншотов: композитор сам сообщает, что в фокусе. Привязки протоколов сгенерированы
pywayland-сканером в protocols/gen (исходные XML — в protocols/xml).
"""

from __future__ import annotations

import threading
import time

from core import BREAK_SEC, Sample


class WaylandWatcher:
    """Долгое подключение к композитору. fileno() — для select, pump() — когда есть данные."""

    def __init__(self, idle_ms: int = BREAK_SEC * 1000, with_idle: bool = True):
        self.idle_ms = idle_ms
        self.with_idle = with_idle
        self.display = None
        self.outputs: dict[int, dict] = {}
        self.ipc = None
        self.seat = None
        self.notifier = None
        self.notification = None
        self.idle_events: list[tuple[str, float]] = []   # ("idle"|"resume", time.time())

    def connect(self) -> None:
        from pywayland.client import Display

        from protocols.gen.dwl_ipc_unstable_v2 import ZdwlIpcManagerV2
        from protocols.gen.ext_idle_notify_v1 import ExtIdleNotifierV1
        from protocols.gen.wayland import WlOutput, WlSeat
        self._WlOutput = WlOutput

        d = Display()
        d.connect()
        self.display = d
        reg = d.get_registry()

        def on_global(registry, gid, interface, version):
            if interface == "zdwl_ipc_manager_v2":
                self.ipc = registry.bind(gid, ZdwlIpcManagerV2, min(version, 2))
                for o in self.outputs.values():
                    self._attach_ipc(o)
            elif interface == "wl_seat" and self.seat is None:
                self.seat = registry.bind(gid, WlSeat, min(version, 7))
            elif interface == "ext_idle_notifier_v1":
                self.notifier = registry.bind(gid, ExtIdleNotifierV1, 1)
            elif interface == "wl_output":
                self._add_output(registry, gid, version)

        def on_global_remove(_registry, gid):
            self.outputs.pop(gid, None)

        reg.dispatcher["global"] = on_global
        reg.dispatcher["global_remove"] = on_global_remove
        self.registry = reg
        d.roundtrip()          # глобалы
        d.roundtrip()          # имена мониторов, состояние dwl
        if self.ipc is None:
            self.close()
            raise RuntimeError("композитор не даёт dwl-ipc (zdwl_ipc_manager_v2)")
        if self.with_idle and self.notifier is not None and self.seat is not None:
            n = self.notifier.get_idle_notification(self.idle_ms, self.seat)
            n.dispatcher["idled"] = lambda _p: self.idle_events.append(("idle", time.time()))
            n.dispatcher["resumed"] = lambda _p: self.idle_events.append(("resume", time.time()))
            self.notification = n
        d.roundtrip()
        d.flush()

    def _add_output(self, registry, gid, version) -> None:
        wo = registry.bind(gid, self._WlOutput, min(version, 4))
        out = {"name": "", "active": False, "appid": "", "title": "", "fullscreen": False,
               "wl": wo, "proxies": [wo]}

        def on_name(_p, name, o=out):
            o["name"] = name

        wo.dispatcher["name"] = on_name
        self.outputs[gid] = out
        if self.ipc is not None:
            self._attach_ipc(out)
        if self.display is not None:
            self.display.flush()

    def _attach_ipc(self, out: dict) -> None:
        if out.get("ipc"):
            return
        io = self.ipc.get_output(out["wl"])
        out["ipc"] = io
        out["proxies"].insert(0, io)

        def setter(key, conv):
            def fn(_p, value, o=out):
                o[key] = conv(value)
            return fn

        io.dispatcher["active"] = setter("active", bool)
        io.dispatcher["fullscreen"] = setter("fullscreen", bool)
        io.dispatcher["title"] = setter("title", str)
        io.dispatcher["appid"] = setter("appid", str)

    def fileno(self) -> int:
        return self.display.get_fd()

    def pump(self) -> None:
        """Прочитать и разобрать пришедшие события. Ошибка — связь потеряна."""
        if self.display is None:
            raise OSError("нет подключения")
        if self.display.dispatch(block=True) == -1:
            raise OSError("dispatch вернул -1")
        self.display.flush()

    def drain_idle(self) -> list[tuple[str, float]]:
        ev, self.idle_events = self.idle_events, []
        return ev

    def monitors(self) -> list[str]:
        return sorted(o["name"] for o in self.outputs.values() if o["name"])

    def active(self) -> Sample | None:
        return pick_active(self.outputs.values())

    def close(self) -> None:
        d, self.display = self.display, None
        self.outputs.clear()
        self.ipc = self.seat = self.notifier = self.notification = None
        if d is not None:
            try:
                d.disconnect()
            except Exception:
                pass


def pick_active(outputs) -> Sample | None:
    """Окно в фокусе на активном мониторе. Пустой монитор без окон — Sample с app «(рабочий стол)»."""
    for o in outputs:
        if o.get("active"):
            app = (o.get("appid") or "").strip()
            title = o.get("title") or ""
            if not app and not title:
                app = "(рабочий стол)"
            return Sample(app=app or "?", title=title, monitor=o.get("name") or "",
                          fullscreen=bool(o.get("fullscreen")))
    return None


def query_once(timeout: float = 3.0) -> dict | None:
    """Короткий запрос для инструментов: {"active": Sample|None, "monitors": [...]}.
    Не дольше timeout: если композитор не отвечает — None."""
    box: dict = {}

    def run():
        w = WaylandWatcher(with_idle=False)
        try:
            w.connect()
            box["res"] = {"active": w.active(), "monitors": w.monitors()}
        except Exception as e:     # нет Wayland, нет dwl-ipc, нет pywayland
            box["err"] = e
        finally:
            w.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("res")
