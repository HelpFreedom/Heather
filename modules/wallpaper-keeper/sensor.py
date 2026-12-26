"""Датчик wallpaper-keeper: сторож обоев.

Раз в минуту (config poll_sec):
  * `awww query` — что на экране. Не то, что последним поставил модуль, — запись «хозяин
    сменил» в историю (это откладывает автосмену на owner_defer_hours и не идёт в лимиты);
  * раз в час — чистка библиотеки ~/pix/wall/heather/ (только файлы, созданные модулем);
  * событие «due» Хизер: обои не менялись ≥ due_hours, не тихие часы, нет записи экрана,
    хозяин за компьютером (ввод за последние active_input_hours), лимиты позволяют смену прямо
    сейчас и прошлое такое событие было не раньше чем due_event_gap_hours назад.

Простой ввода — протокол Wayland ext-idle-notify (pywayland): композитор сам говорит, что
клавиатуры и мыши не касались N часов. Если протокола нет — считаю, что хозяин рядом (событие
всё равно не чаще раза в 6 ч). Сон компьютера переживается сам: цикл на select с тайм-аутом,
к демону — новое соединение на каждое событие, к Wayland — переподключение после обрыва.
Событие — только данные: оно ничего не запускает.
"""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import sys
import time
import traceback

from core import (MODULE, Keeper, WallError, fmt_t, is_due, last_any_change, next_allowed)

STARTUP_DELAY = 15.0
WAYLAND_RETRY = 300.0
CLEANUP_EVERY = 3600.0


def log(msg: str) -> None:
    print(f"{MODULE}: {msg}", flush=True)


class Notifier:
    """Событие демону: одна JSON-строка на соединение, одна строка ответа."""

    def __init__(self, sock_path: str | None, timeout: float = 5.0):
        self.sock_path = sock_path
        self.timeout = timeout

    def send(self, kind: str, text: str, urgency: str = "low") -> bool:
        if not self.sock_path:
            return False
        payload = {"op": "event", "module": MODULE, "kind": kind, "text": text[:600],
                   "urgency": urgency}
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.sock_path)
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n") and len(buf) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            resp = json.loads(buf or b"{}")
            ok = isinstance(resp, dict) and resp.get("ok") is True
            if not ok:
                log(f"демон не принял событие: {str(resp)[:200]}")
            return ok
        except (OSError, ValueError) as e:
            log(f"событие не ушло: {e}")
            return False
        finally:
            s.close()


class IdleWatch:
    """ext-idle-notify v1/v2: idled — ввода не было timeout_ms; resumed — ввод вернулся.
    idle: None — не знаю (нет подключения), False — хозяин трогал ввод, True — давно нет."""

    def __init__(self, timeout_ms: int):
        self.timeout_ms = max(60_000, min(int(timeout_ms), 2**31 - 1))
        self.display = None
        self.idle: bool | None = None
        self._keep: tuple = ()

    def active(self) -> bool:
        return self.idle is not True

    def connect(self) -> None:
        from pywayland.client import Display
        from pywayland.protocol.ext_idle_notify_v1 import ExtIdleNotifierV1
        from pywayland.protocol.wayland import WlSeat

        d = Display()
        d.connect()
        self.display = d
        found: dict = {}
        reg = d.get_registry()

        def on_global(registry, gid, interface, version):
            if interface == "wl_seat" and "seat" not in found:
                found["seat"] = registry.bind(gid, WlSeat, min(version, 7))
            elif interface == "ext_idle_notifier_v1":
                v = min(version, 2)
                found["notifier"] = (registry.bind(gid, ExtIdleNotifierV1, v), v)

        reg.dispatcher["global"] = on_global
        d.roundtrip()
        if "seat" not in found or "notifier" not in found:
            raise OSError("композитор не даёт ext-idle-notify")
        notifier, v = found["notifier"]
        get = notifier.get_input_idle_notification if v >= 2 else notifier.get_idle_notification
        note = get(self.timeout_ms, found["seat"])
        note.dispatcher["idled"] = lambda _p: self._set(True)
        note.dispatcher["resumed"] = lambda _p: self._set(False)
        self._keep = (reg, found, note)
        d.roundtrip()
        if self.idle is None:
            self.idle = False       # таймер простоя идёт с этой минуты

    def _set(self, idle: bool) -> None:
        self.idle = idle

    def fileno(self) -> int:
        return self.display.get_fd()

    def pump(self) -> None:
        if self.display is None or self.display.dispatch(block=True) == -1:
            raise OSError("связь с Wayland потеряна")
        self.display.flush()

    def close(self) -> None:
        # Сохраняем ссылки на объекты Wayland до освобождения их через Display.
        # Иначе финализаторы CFFI могут вызвать wl_proxy_destroy после закрытия дисплея.
        d, self.display, self.idle = self.display, None, None
        if d is not None:
            try:
                d.disconnect()
            except Exception:        # noqa: BLE001 — уже оборвано
                pass
        self._keep = ()


class Sensor:
    def __init__(self, keeper: Keeper, notifier: Notifier, idle_active=lambda: True,
                 clock=time.time):
        self.keeper = keeper
        self.notifier = notifier
        self.idle_active = idle_active
        self.clock = clock
        self.last_due_sent: float | None = None

    def tick(self) -> list[str]:
        """Один проход сторожа. → что сделано (для журнала и тестов)."""
        done = []
        res = self.keeper.observe()
        if res:
            done.append(json.dumps(res, ensure_ascii=False))
        st = self.keeper.store.load()
        now = self.clock()
        lc = st.get("last_cleanup")
        if not isinstance(lc, (int, float)) or now - lc >= CLEANUP_EVERY or lc > now + 60:
            removed = self.keeper.cleanup()
            if removed:
                done.append(f"чистка: {len(removed)}")
        if self.maybe_due():
            done.append("due")
        return done

    def maybe_due(self) -> bool:
        k = self.keeper
        cfg = k.store.config()
        st = k.store.load()
        now = self.clock()
        if not is_due(st, cfg, now):
            return False
        gap = cfg["due_event_gap_hours"] * 3600
        for last in (st.get("last_due_event"), self.last_due_sent):
            if isinstance(last, (int, float)) and 0 <= now - last < gap:
                return False
        if k.recording() or not self.idle_active():
            return False
        t, _ = next_allowed(st, cfg, now, False)
        if t > now:
            return False
        last = last_any_change(st)
        hours = f"{(now - last) / 3600:.0f} ч" if last else "давно"
        cur = os.path.basename(st.get("expected") or "") or "неизвестно какие"
        text = (f"Обои не менялись {hours} (сейчас {cur}, с {fmt_t(last, now)}). Если хочется, "
                "нарисуй новые по нашему контексту в стиле игрового арта (image-gen, 16:9) и поставь "
                "через wallpaper_set — лимиты сейчас позволяют. Это напоминание, решаешь ты.")
        if not self.notifier.send("due", text, "low"):
            return False
        self.last_due_sent = now
        try:
            with k.store.lock(wait=10):
                st = k.store.load()
                st["last_due_event"] = now
                k.store.save(st)
        except (WallError, OSError) as e:
            log(f"отметка о событии не записалась: {e}")
        k.log("событие due отправлено")
        return True


def main() -> None:
    keeper = Keeper()
    cfg = keeper.store.config()
    notifier = Notifier(os.environ.get("HEATHER_SOCKET"))
    idle = IdleWatch(int(cfg["active_input_hours"] * 3600 * 1000))
    sensor = Sensor(keeper, notifier, idle_active=idle.active)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        _run(keeper, sensor, idle, cfg)
    finally:
        idle.close()


def _run(keeper: Keeper, sensor: Sensor, idle: IdleWatch, cfg: dict) -> None:
    poll = max(30.0, float(cfg["poll_sec"]))
    next_tick = time.monotonic() + STARTUP_DELAY
    wl_retry = 0.0
    wl_warned = False
    log("сторож обоев запущен")
    while True:
        mono = time.monotonic()
        if idle.display is None and mono >= wl_retry:
            try:
                idle.connect()
                log("простой ввода: ext-idle-notify подключён")
                wl_warned = False
            except Exception as e:     # noqa: BLE001 — нет Wayland/pywayland/протокола
                idle.close()
                wl_retry = mono + WAYLAND_RETRY
                if not wl_warned:
                    log(f"простой ввода не узнать ({e}); считаю, что хозяин рядом")
                    wl_warned = True
        wait = max(0.0, min(next_tick - mono, 60.0))
        if idle.display is not None:
            try:
                idle.display.flush()
                r, _, _ = select.select([idle.fileno()], [], [], wait)
                if r:
                    idle.pump()
            except Exception as e:     # noqa: BLE001
                log(f"Wayland оборвался ({e}) — переподключусь")
                idle.close()
                wl_retry = time.monotonic() + 30
        else:
            time.sleep(wait)
        if time.monotonic() >= next_tick:
            try:
                for line in sensor.tick():
                    log(line)
            except Exception:          # noqa: BLE001 — сторож не должен падать из-за одного прохода
                log("ошибка прохода: " + traceback.format_exc(limit=3).replace("\n", " | ")[:500])
            try:
                poll = max(30.0, float(keeper.store.config()["poll_sec"]))
            except Exception:          # noqa: BLE001
                pass
            next_tick = time.monotonic() + poll


if __name__ == "__main__":
    main()
