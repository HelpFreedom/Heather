"""Сон и пробуждение через systemd-logind.

Модуль держит delay-блокировку сна (Inhibit("sleep", …, "delay")). Когда logind шлёт
PrepareForSleep(true), SleepGuard в отдельном потоке выполняет работу «перед сном» (stop
куба с повторами) и ждёт её не дольше hold_max, после чего в любом случае закрывает
дескриптор блокировки — система засыпает. При PrepareForSleep(false) блокировка берётся
заново и вызывается on_wake.

hold_max — не больше HOLD_MAX = 8 с и не больше, чем logind на самом деле ждёт задержанные
блокировки (InhibitDelayMaxSec, по умолчанию 5 с; читается из logind, fit_logind): после
этого срока logind усыпляет систему, не дожидаясь нас, и работа, начатая позже, замерла бы
посреди команды до пробуждения. Сон мы не задерживаем дольше, чем разрешено.
"""

from __future__ import annotations

import os
import threading
import time

HOLD_MAX = 8.0          # блокировка сна — не дольше
WORK_MARGIN = 0.5       # работа должна уложиться в hold_max - WORK_MARGIN
LOGIND_MARGIN = 0.3     # сигнал о сне доходит до нас чуть позже, чем logind начал отсчёт
HOLD_MIN = 1.0


class SleepGuard:
    """Логика без D-Bus: take_inhibitor() → fd; work(deadline) → результат (в потоке);
    done(результат или None, если не уложились) и on_wake() — в вызывающем потоке."""

    def __init__(self, take_inhibitor, work, done=None, on_wake=None, clock=time.monotonic,
                 log=print, hold_max: float = HOLD_MAX, close=os.close, allowed=lambda: True):
        self.take_inhibitor = take_inhibitor
        self.work = work
        self.done = done
        self.on_wake = on_wake
        self.clock = clock
        self.log = log
        self.hold_max = hold_max
        self.hold_cap = hold_max
        self.close = close
        self.allowed = allowed          # модуль включён (config.json: enabled)
        self.fd: int | None = None
        self.sleeping = False

    def arm(self) -> bool:
        """Взять блокировку, если её нет. False — не получилось (повторим позже)."""
        if self.fd is not None:
            return True
        if not self.allowed():
            return False
        try:
            self.fd = self.take_inhibitor()
        except Exception as e:
            self.log(f"gearcube-guard: блокировку сна взять не удалось: {e}")
            self.fd = None
            return False
        return True

    def fit_logind(self, delay: float | None) -> float:
        """Уложиться в срок logind (InhibitDelayMaxSec, с). None — срок не узнать: hold_cap."""
        if isinstance(delay, (int, float)) and delay > 0:
            self.hold_max = max(HOLD_MIN, min(self.hold_cap, delay - LOGIND_MARGIN))
        else:
            self.hold_max = self.hold_cap
        return self.hold_max

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                self.close(fd)
            except OSError:
                pass

    def prepare_for_sleep(self, going: bool) -> None:
        if going:
            self._before_sleep()
        else:
            self.sleeping = False
            self.arm()
            if self.on_wake is not None:
                try:
                    self.on_wake()
                except Exception as e:
                    self.log(f"gearcube-guard: ошибка при пробуждении: {e!r}")

    def _before_sleep(self) -> None:
        if self.sleeping:
            return
        self.sleeping = True
        t0 = self.clock()
        deadline = time.time() + self.hold_max - WORK_MARGIN    # для Controller — по стенным часам
        box: dict = {}

        def run():
            try:
                box["result"] = self.work(deadline)
            except Exception as e:      # работа не должна мешать сну
                box["error"] = e

        t = threading.Thread(target=run, name="gearcube-sleep", daemon=True)
        t.start()
        t.join(self.hold_max)
        self.release()                  # отпускаем сон — только после работы или по таймауту
        took = self.clock() - t0
        if t.is_alive():
            self.log(f"gearcube-guard: перед сном не уложились в {self.hold_max:.0f} с — отпускаю сон")
            result = None
        else:
            if "error" in box:
                self.log(f"gearcube-guard: ошибка перед сном: {box['error']!r}")
            result = box.get("result")
        self.log(f"gearcube-guard: блокировка сна отпущена через {took:.1f} с")
        if self.done is not None:
            try:
                self.done(result)
            except Exception as e:
                self.log(f"gearcube-guard: ошибка после работы перед сном: {e!r}")


class Logind:
    """Связь с logind по системной шине (Gio). Сигналы приходят в главный цикл GLib."""

    def __init__(self, on_prepare, log=print):
        from gi.repository import Gio
        self.Gio = Gio
        self.on_prepare = on_prepare
        self.log = log
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.sub = self.bus.signal_subscribe(
            "org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
            "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE, self._on_signal)
        self.session = None

    def _on_signal(self, _conn, _sender, _path, _iface, _signal, params):
        try:
            going = bool(params.unpack()[0])
        except Exception:
            return
        self.on_prepare(going)

    def take_inhibitor(self) -> int:
        from gi.repository import GLib
        Gio = self.Gio
        res, fdlist = self.bus.call_with_unix_fd_list_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
            "Inhibit", GLib.Variant("(ssss)", ("sleep", "Хизер: gearcube-guard",
                                               "Остановить Gear Cube перед сном", "delay")),
            GLib.VariantType("(h)"), Gio.DBusCallFlags.NONE, 3000, None, None)
        fds = fdlist.steal_fds() if fdlist is not None else []
        idx = res.unpack()[0]
        fd = fds[idx]
        for i, other in enumerate(fds):     # лишних дескрипторов не держим
            if i != idx:
                os.close(other)
        return fd

    def inhibit_delay_max(self) -> float | None:
        """InhibitDelayMaxUSec из logind, в секундах; None — не узнать."""
        from gi.repository import GLib
        Gio = self.Gio
        try:
            v = self.bus.call_sync(
                "org.freedesktop.login1", "/org/freedesktop/login1",
                "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", ("org.freedesktop.login1.Manager", "InhibitDelayMaxUSec")),
                GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
            return float(v) / 1e6 if isinstance(v, int) and v > 0 else None
        except Exception:
            return None

    def locked_hint(self) -> bool:
        """LockedHint графической сессии пользователя (если локер его ставит)."""
        from gi.repository import GLib
        Gio = self.Gio
        try:
            if self.session is None:
                v = self.bus.call_sync(
                    "org.freedesktop.login1", "/org/freedesktop/login1/user/self",
                    "org.freedesktop.DBus.Properties", "Get",
                    GLib.Variant("(ss)", ("org.freedesktop.login1.User", "Display")),
                    GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                path = v[1] if isinstance(v, tuple) and len(v) == 2 else ""
                if not path or path == "/":
                    return False
                self.session = Gio.DBusProxy.new_sync(
                    self.bus, Gio.DBusProxyFlags.DO_NOT_AUTO_START, None,
                    "org.freedesktop.login1", path, "org.freedesktop.login1.Session", None)
            v = self.session.get_cached_property("LockedHint")
            return bool(v.unpack()) if v is not None else False
        except Exception:
            self.session = None
            return False

    def close(self) -> None:
        try:
            self.bus.signal_unsubscribe(self.sub)
        except Exception:
            pass
