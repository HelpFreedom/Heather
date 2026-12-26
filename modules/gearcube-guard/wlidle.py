"""Простой ввода и полноэкранные окна из Wayland (dwl).

  ext-idle-notify v2 — get_input_idle_notification: простой клавиатуры и мыши, idle-inhibit
                       плееров не учитывается (фильм — отдельный признак, а не «нет простоя»).
                       На v1 — обычное уведомление (с учётом idle-inhibit).
  dwl-ipc v2         — на каждом мониторе: полноэкранно ли окно в фокусе, его app_id и
                       заголовок. Содержимое окон не читается.

Привязки — в protocols/gen (сгенерированы pywayland-сканером, как в модуле work-watch).
"""

from __future__ import annotations

import time

from presence import window_label


class WaylandWatcher:
    """Подключение к композитору. fileno() — для GLib/select, pump() — когда есть данные."""

    def __init__(self, idle_ms: int):
        self.idle_ms = int(idle_ms)
        self.display = None
        self.outputs: dict[int, dict] = {}
        self.ipc = None
        self.seat = None
        self.notifier = None
        self.notifier_version = 0
        self.notification = None
        self.probe = None                   # короткое уведомление (подтвердить возвращение)
        self.idle_events: list[tuple[str, float]] = []   # ("idle"|"resume"|"probe_*", time.time())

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
            if interface == "zdwl_ipc_manager_v2" and self.ipc is None:
                self.ipc = registry.bind(gid, ZdwlIpcManagerV2, min(version, 2))
                for o in self.outputs.values():
                    self._attach_ipc(o)
            elif interface == "wl_seat" and self.seat is None:
                self.seat = registry.bind(gid, WlSeat, min(version, 7))
            elif interface == "ext_idle_notifier_v1" and self.notifier is None:
                self.notifier_version = min(version, 2)
                self.notifier = registry.bind(gid, ExtIdleNotifierV1, self.notifier_version)
            elif interface == "wl_output":
                self._add_output(registry, gid, version)

        def on_global_remove(_registry, gid):
            self.outputs.pop(gid, None)

        reg.dispatcher["global"] = on_global
        reg.dispatcher["global_remove"] = on_global_remove
        self.registry = reg
        d.roundtrip()          # глобалы
        d.roundtrip()          # состояние dwl
        if self.notifier is None or self.seat is None:
            self.close()
            raise RuntimeError("композитор не даёт ext-idle-notify")
        self._make_notification()
        d.roundtrip()
        d.flush()

    def _make_notification(self) -> None:
        if self.notification is not None:
            try:
                self.notification.destroy()
            except Exception:
                pass
            self.notification = None
        if self.notifier_version >= 2:
            n = self.notifier.get_input_idle_notification(self.idle_ms, self.seat)
        else:
            n = self.notifier.get_idle_notification(self.idle_ms, self.seat)
        n.dispatcher["idled"] = lambda _p: self.idle_events.append(("idle", time.time()))
        n.dispatcher["resumed"] = lambda _p: self.idle_events.append(("resume", time.time()))
        self.notification = n

    def set_probe(self, on: bool, sec: float = 15.0) -> None:
        """Короткое уведомление о простое: «probe_resume» — ввод после паузы ≥ sec.
        Держится, только пока датчик ждёт возвращения хозяина."""
        if self.display is None or self.notifier is None:
            return
        if on and self.probe is None:
            ms = int(sec * 1000)
            if self.notifier_version >= 2:
                n = self.notifier.get_input_idle_notification(ms, self.seat)
            else:
                n = self.notifier.get_idle_notification(ms, self.seat)
            n.dispatcher["idled"] = lambda _p: self.idle_events.append(("probe_idle", time.time()))
            n.dispatcher["resumed"] = lambda _p: self.idle_events.append(("probe_resume", time.time()))
            self.probe = n
            self.display.flush()
        elif not on and self.probe is not None:
            try:
                self.probe.destroy()
            except Exception:
                pass
            self.probe = None
            self.display.flush()

    def reset_idle(self) -> None:
        """После пробуждения: начать отсчёт простоя заново."""
        if self.display is None or self.notifier is None:
            return
        self._make_notification()
        self.idle_events.clear()
        self.display.flush()

    def _add_output(self, registry, gid, version) -> None:
        wo = registry.bind(gid, self._WlOutput, min(version, 4))
        out = {"appid": "", "title": "", "fullscreen": False, "wl": wo, "proxies": [wo]}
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

    def fullscreen(self) -> list[str]:
        return fullscreen_windows(self.outputs.values())

    def close(self) -> None:
        d, self.display = self.display, None
        self.outputs.clear()
        self.ipc = self.seat = self.notifier = self.notification = self.probe = None
        if d is not None:
            try:
                d.disconnect()
            except Exception:
                pass


def fullscreen_windows(outputs) -> list[str]:
    """«app «заголовок»» для каждого монитора, где окно в фокусе — во весь экран."""
    out = []
    for o in outputs:
        if o.get("fullscreen") and (o.get("appid") or o.get("title")):
            out.append(window_label(o.get("appid") or "", o.get("title") or ""))
    return out
