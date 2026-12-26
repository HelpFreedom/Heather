"""Датчик heather-timers: следит за временем и будит Хизер по её таймерам.

Каждые ≤ 5 с (и точно к ближайшему сроку) читает state/timers.json. Сработавшие таймеры
уходят демону одним событием kind="timer" через $HEATHER_SOCKET — тем же каналом, что у
work-watch и gearcube-guard. Таймер считается сработавшим, только когда демон ответил ok;
иначе — повтор через 15 с.

  * сон компьютера: сигнал PrepareForSleep от logind (системная шина) и, на всякий случай,
    скачок CLOCK_BOOTTIME относительно CLOCK_MONOTONIC. После пробуждения ждём 20 с (сеть,
    демон), потом всё просроченное — одним событием с пометкой «опоздал на N минут»;
  * запись экрана (Super+R: $XDG_RUNTIME_DIR/screenrec.pid или процесс записи) — событий нет,
    они ждут и приходят одним событием сразу после записи;
  * не чаще одного события в 65 с и не больше 10 событий в час;
  * config.json "enabled": false — молчит (таймеры остаются в файле).
Модуль ничего не выполняет по тексту заметок: он только передаёт их Хизер.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import stat
import sys
import time
from pathlib import Path

from timers import (HOUR, MAX_PER_HOUR, MODULE, TEXT_MAX, StateError, Store, event_text,
                    load_config, mark_fired)

TICK_SEC = 5.0
MIN_DELAY = 0.2
EVENT_GAP = 65.0          # демон понижает "high" чаще раза в 60 с — держим запас
RETRY_SEC = 15.0          # демон не ответил — повтор
WAKE_DELAY = 20.0         # после пробуждения: сеть и демон
STARTUP_DELAY = 10.0      # после запуска датчика (загрузка, перезапуск демона)
DRIFT_SLEEP_SEC = 5.0     # BOOTTIME ушёл вперёд MONOTONIC больше чем на 5 с — был сон
RECONNECT_SEC = 30
RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}


def log(msg: str) -> None:
    print(f"heather-timers: {msg}", flush=True)


# ====================================================================== запись экрана
def _comms(proc: str = "/proc"):
    try:
        entries = os.listdir(proc)
    except OSError:
        return
    for e in entries:
        if e.isdigit():
            try:
                yield Path(proc, e, "comm").read_text().strip()
            except OSError:
                continue


def is_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Как у gearcube-guard: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid) или процесс
    wf-recorder / wl-screenrec / gpu-screen-recorder."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    return any(c in RECORDERS for c in _comms(proc))


def boottime() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


# ====================================================================== канал к демону
class Notifier:
    """Событие демону: одна JSON-строка на соединение, одна строка ответа. Соединение каждый
    раз новое — после сна или перезапуска демона переподключаться не к чему."""

    def __init__(self, sock_path: str | None, gap: float = EVENT_GAP, retry: float = RETRY_SEC,
                 timeout: float = 3.0):
        self.sock_path = sock_path
        self.gap = gap
        self.retry = retry
        self.timeout = timeout
        self.next_at = 0.0

    def wait(self, now: float) -> float:
        if self.next_at - now > max(self.gap, self.retry):    # часы ушли назад
            self.next_at = now
        return max(0.0, self.next_at - now)

    def ready(self, now: float) -> bool:
        return bool(self.sock_path) and self.wait(now) <= 0

    def send(self, kind: str, text: str, urgency: str, now: float, *, timers=None) -> bool:
        if not self.ready(now):
            return False
        payload = {"op": "event", "module": MODULE, "kind": kind, "text": text[:TEXT_MAX],
                   "urgency": urgency}
        if timers:
            payload["timers"] = timers
        ok = False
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
        except (OSError, ValueError) as e:
            log(f"событие не ушло: {e}")
        finally:
            s.close()
        self.next_at = now + (self.gap if ok else self.retry)
        return ok


# ====================================================================== логика
def _clamp(d: float) -> float:
    return min(TICK_SEC, max(MIN_DELAY, d))


class Sensor:
    def __init__(self, store: Store, notifier: Notifier, recording=is_recording, clock=time.time,
                 config=load_config, mono=time.monotonic, boot=boottime,
                 startup_delay: float = STARTUP_DELAY, wake_delay: float = WAKE_DELAY):
        self.store = store
        self.notifier = notifier
        self.recording = recording
        self.clock = clock
        self.config = config
        self.mono = mono
        self.boot = boot
        self.wake_delay = wake_delay
        self.started = clock()
        self.hold_until = self.started + startup_delay
        self.last_wake: float | None = None
        self.drift: float | None = None
        self.held_by_recording = False
        self.delivered: set[str] = set()    # ушли демону, но mark_fired не записался
        self.enabled: bool | None = None
        self.state_broken_logged = False
        self.limit_logged = False

    # ------------------------------------------------------------------ сон
    def on_wake(self, how: str = "logind") -> None:
        now = self.clock()
        self.last_wake = now
        self.hold_until = max(self.hold_until, now + self.wake_delay)
        log(f"проснулись ({how}); просроченное — через {int(self.wake_delay)} с")

    def _check_drift(self) -> None:
        try:
            d = self.boot() - self.mono()
        except (OSError, AttributeError, ValueError):
            return
        if self.drift is not None and d - self.drift > DRIFT_SLEEP_SEC:
            recent = self.last_wake is not None and 0 <= self.clock() - self.last_wake < 60
            if not recent:              # logind уже сообщил об этом пробуждении
                self.on_wake("часы")
        self.drift = d

    def _reason(self, batch: list[dict]) -> str:
        if self.last_wake is not None and any(t["due"] < self.last_wake for t in batch):
            return "компьютер спал"
        if self.held_by_recording:
            return "шла запись экрана, события ждали её конца"
        if any(t["due"] < self.started for t in batch):
            return "датчик таймеров не работал (выключение или перезапуск)"
        return ""

    # ------------------------------------------------------------------ такт
    def tick(self) -> float:
        """Один такт. Возвращает, через сколько секунд нужен следующий."""
        self._check_drift()
        now = self.clock()
        cfg = self.config()
        if cfg["enabled"] != self.enabled:
            self.enabled = cfg["enabled"]
            log("включён" if self.enabled else
                ("config.json испорчен — молчу" if cfg.get("broken") else "выключен (config.json)"))
        if not self.enabled:
            return TICK_SEC
        try:
            data = self.store.read()
            self.state_broken_logged = False
        except StateError as e:
            if not self.state_broken_logged:
                log(f"timers.json не читается ({e}) — откладываю его в timers.json.broken")
                self.state_broken_logged = True
            try:
                with self.store.edit():
                    pass
            except OSError as e2:
                log(f"не удалось починить состояние: {e2}")
            return TICK_SEC
        timers = [t for t in data["timers"] if t["id"] not in self.delivered]
        self.delivered &= {t["id"] for t in data["timers"]}
        if not timers:
            self.held_by_recording = False
            return TICK_SEC
        due = [t for t in timers if t["due"] <= now]
        if not due:
            return _clamp(min(t["due"] for t in timers) - now)
        if now < self.hold_until:
            return _clamp(self.hold_until - now)
        if self.recording():
            if not self.held_by_recording:
                log(f"идёт запись экрана — {len(due)} таймер(ов) ждут её конца")
            self.held_by_recording = True
            return TICK_SEC
        if not self.notifier.sock_path:
            return TICK_SEC
        if not self.notifier.ready(now):
            return _clamp(self.notifier.wait(now))
        recent = sorted(s for s in data["sent"] if 0 <= now - s < HOUR)
        if len(recent) >= MAX_PER_HOUR:
            if not self.limit_logged:
                log(f"за час уже {MAX_PER_HOUR} событий — жду")
                self.limit_logged = True
            return _clamp(recent[0] + HOUR - now)
        self.limit_logged = False
        reason = self._reason(due)
        text = event_text(due, now, reason)
        # Повтор после потери ответа может прийти уже с другим составом пачки.
        # Номер вместе с моментом создания устойчив к изменению текста «опоздал».
        items = [{"key": f"{t['id']}@{float(t['created'])}", "text": event_text([t], now, reason)}
                 for t in sorted(due, key=lambda row: row["due"])]
        if self.notifier.send("timer", text, cfg["urgency"], now, timers=items):
            ids = [t["id"] for t in due]
            self.held_by_recording = False
            try:
                gone = mark_fired(self.store, ids, now)
            except OSError as e:        # событие ушло, а файл не записался — не повторять его
                self.delivered.update(ids)
                log(f"событие отправлено ({', '.join(ids)}), но состояние не сохранилось: {e}")
                return TICK_SEC
            log(f"событие отправлено, демон принял: {', '.join(t['id'] for t in gone) or '—'}")
            return MIN_DELAY
        return _clamp(self.notifier.wait(now))


# ====================================================================== проводка
class Logind:
    """Только подписка на PrepareForSleep (без блокировки сна)."""

    def __init__(self, on_prepare, on_closed):
        from gi.repository import Gio
        self.on_prepare = on_prepare
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.bus.set_exit_on_close(False)
        self.closed_id = self.bus.connect("closed", lambda *_a: on_closed())
        self.sub = self.bus.signal_subscribe(
            "org.freedesktop.login1", "org.freedesktop.login1.Manager", "PrepareForSleep",
            "/org/freedesktop/login1", None, Gio.DBusSignalFlags.NONE, self._on_signal)

    def _on_signal(self, _conn, _sender, _path, _iface, _signal, params):
        try:
            going = bool(params.unpack()[0])
        except Exception:  # noqa: BLE001
            return
        self.on_prepare(going)

    def close(self) -> None:
        try:
            self.bus.signal_unsubscribe(self.sub)
            self.bus.disconnect(self.closed_id)
        except Exception:  # noqa: BLE001
            pass


class Runtime:
    def __init__(self):
        from gi.repository import GLib
        self.GLib = GLib
        self.loop = GLib.MainLoop()
        sock = os.environ.get("HEATHER_SOCKET")
        if not sock:
            log("нет HEATHER_SOCKET — события отправлять некуда")
        self.sensor = Sensor(Store(), Notifier(sock))
        self.logind: Logind | None = None
        self.next_logind = 0.0
        self.tick_src = None

    # --- logind
    def _ensure_logind(self) -> None:
        if self.logind is not None or time.monotonic() < self.next_logind:
            return
        try:
            self.logind = Logind(self._on_prepare, self._on_bus_closed)
            log("связь с logind есть")
        except Exception as e:  # noqa: BLE001
            log(f"нет связи с logind ({e}); пробую каждые {RECONNECT_SEC} с, сон замечу и по часам")
            self.next_logind = time.monotonic() + RECONNECT_SEC

    def _on_bus_closed(self) -> None:
        log("системная шина закрылась — переподключусь")
        if self.logind is not None:
            self.logind.close()
        self.logind = None
        self.next_logind = time.monotonic() + 5

    def _on_prepare(self, going: bool) -> None:
        if going:
            log("компьютер засыпает")
            return
        self.sensor.on_wake("logind")
        self._schedule(MIN_DELAY)

    # --- такт
    def _schedule(self, delay: float) -> None:
        if self.tick_src is not None:
            self.GLib.source_remove(self.tick_src)
        self.tick_src = self.GLib.timeout_add(max(int(MIN_DELAY * 1000), int(delay * 1000)), self._on_tick)

    def _on_tick(self) -> bool:
        self.tick_src = None
        delay = TICK_SEC
        try:
            self._ensure_logind()
            delay = self.sensor.tick()
        except Exception as e:  # noqa: BLE001 — датчик не должен падать из-за одного такта
            log(f"ошибка такта: {e!r}")
        self._schedule(delay)
        return False

    def _on_stdin(self, _fd, _cond) -> bool:
        try:
            line = sys.stdin.readline()
        except (OSError, ValueError):
            line = ""
        if not line:                # демон закрыл канал — выходим, он перезапустит
            self.loop.quit()
            return False
        return True                 # команды от демона (fan_action и т. п.) не нужны

    def run(self) -> None:
        GLib = self.GLib
        try:
            if stat.S_ISFIFO(os.fstat(0).st_mode):
                GLib.io_add_watch(0, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP,
                                  self._on_stdin)
        except OSError:
            pass
        try:
            from gi.repository import GLibUnix
            add_signal = GLibUnix.signal_add
        except (ImportError, AttributeError):
            add_signal = GLib.unix_signal_add
        for sig in (signal.SIGTERM, signal.SIGINT):
            add_signal(GLib.PRIORITY_HIGH, sig, self._quit)
        try:                                # будильник компьютера: файл — по тому, что в таймерах
            self.sensor.store.write_wake()
        except Exception as e:  # noqa: BLE001
            log(f"файл будильника не обновился: {e!r}")
        log("датчик запущен")
        self._schedule(MIN_DELAY)
        self.loop.run()
        if self.logind is not None:
            self.logind.close()
        log("датчик остановлен")

    def _quit(self) -> bool:
        self.loop.quit()
        return False


def main() -> None:
    os.umask(0o077)
    Runtime().run()


if __name__ == "__main__":
    main()
