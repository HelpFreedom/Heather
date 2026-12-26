"""Датчик work-watch: раз в INTERVAL секунд смотрит, какое окно в фокусе, и копит агрегаты.

События нервной системе (через $HEATHER_SOCKET):
  long_session — работает без перерыва дольше 3 часов (не чаще раза в 2 часа);
  night        — активен после 03:00 (раз за ночь).
Пока идёт запись экрана, событий не шлёт (они подождут). Сон машины и потерю Wayland
переживает: время сна не зачитывается, подключение восстанавливается само.
"""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import stat
import sys
import time

from core import INTERVAL, STATE_FILE, TMP_DIR, Tracker, load_state, save_state
from screen import is_recording, sweep_tmp

MODULE = "work-watch"
SAVE_EVERY = 60
RECONNECT_SEC = 30
EVENT_GAP = 60


def log(msg: str) -> None:
    print(msg, flush=True)


class Notifier:
    """Шлёт событие демону: одна JSON-строка на соединение, читает строку ответа."""

    def __init__(self, sock_path: str | None, module: str = MODULE, min_gap: float = EVENT_GAP,
                 timeout: float = 10.0):
        self.sock_path = sock_path
        self.module = module
        self.min_gap = min_gap
        self.timeout = timeout
        self.last_try: float | None = None

    def send(self, kind: str, text: str, urgency: str, now: float) -> bool:
        if not self.sock_path:
            return False
        if self.last_try is not None and 0 <= now - self.last_try < self.min_gap:
            return False
        self.last_try = now
        payload = {"op": "event", "module": self.module, "kind": kind, "text": text,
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
        except (OSError, ValueError) as e:
            log(f"событие {kind} не ушло: {e}")
            return False
        finally:
            s.close()
        return bool(isinstance(resp, dict) and resp.get("ok"))


class Sensor:
    def __init__(self, tracker: Tracker, notifier: Notifier, recording=is_recording,
                 state_file=STATE_FILE, clock=time.time):
        self.tracker = tracker
        self.notifier = notifier
        self.recording = recording
        self.state_file = state_file
        self.clock = clock
        self.last_save = 0.0

    def step(self, sample, monitors=None, idle_events=()) -> list[str]:
        """Один такт: простой → учёт → события → сохранение. Возвращает отправленные виды."""
        for kind, ts in idle_events:
            if kind == "idle":
                self.tracker.on_idle(ts)
            else:
                self.tracker.on_resume(ts)
        now = self.clock()
        self.tracker.tick(now, sample)
        if monitors is not None:
            self.tracker.state["monitors"] = list(monitors)
        sent = []
        if not self.recording():
            for ev in self.tracker.due_events(now):
                if self.notifier.send(ev.kind, ev.text, ev.urgency, now):
                    self.tracker.mark_sent(ev.kind, now)
                    sent.append(ev.kind)
                break               # не больше одного события за такт
        if sent or not 0 <= now - self.last_save < SAVE_EVERY:
            self.save(now)
        return sent

    def save(self, now: float | None = None) -> None:
        try:
            save_state(self.tracker.state, self.state_file)
            self.last_save = self.clock() if now is None else now
        except OSError as e:
            log(f"не сохранить состояние: {e}")


def _stdin_is_pipe() -> bool:
    try:
        return stat.S_ISFIFO(os.fstat(0).st_mode)
    except OSError:
        return False


def main() -> None:
    try:
        os.nice(19)
    except OSError:
        pass
    os.umask(0o077)
    from wlwatch import WaylandWatcher

    stop = False

    def on_signal(_sig, _frm):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    tracker = Tracker(load_state(STATE_FILE, time.time()), time.time())
    sensor = Sensor(tracker, Notifier(os.environ.get("HEATHER_SOCKET")))
    watch_stdin = _stdin_is_pipe()
    watcher = None
    next_connect = 0.0
    connect_failed_logged = False
    next_tick = time.monotonic()
    log("work-watch: датчик запущен")

    while not stop:
        mono = time.monotonic()
        if watcher is None and mono >= next_connect:
            w = WaylandWatcher()
            try:
                w.connect()
                watcher = w
                tracker.reset_idle()
                if connect_failed_logged:
                    log("work-watch: связь с Wayland восстановлена")
                connect_failed_logged = False
            except Exception as e:
                w.close()
                if not connect_failed_logged:
                    log(f"work-watch: нет связи с Wayland ({e}), пробую каждые {RECONNECT_SEC} с")
                    connect_failed_logged = True
                next_connect = mono + RECONNECT_SEC

        fds = []
        if watcher is not None:
            fds.append(watcher.fileno())
        if watch_stdin:
            fds.append(0)
        timeout = max(0.0, next_tick - time.monotonic())
        if watcher is None:
            timeout = min(timeout, max(0.0, next_connect - time.monotonic()))
        try:
            ready, _, _ = select.select(fds, [], [], timeout)
        except InterruptedError:
            continue
        except (OSError, ValueError):
            ready = []

        if watcher is not None and watcher.fileno() in ready:
            try:
                watcher.pump()
            except Exception as e:
                log(f"work-watch: потеряна связь с Wayland: {e}")
                watcher.close()
                watcher = None
                tracker.reset_idle()
                next_connect = time.monotonic() + 5
        if 0 in ready:
            if not sys.stdin.readline():      # демон закрыл канал — выходим, он перезапустит
                break

        if time.monotonic() >= next_tick:
            next_tick = time.monotonic() + INTERVAL
            try:
                if watcher is not None:
                    sensor.step(watcher.active(), watcher.monitors(), watcher.drain_idle())
                else:
                    sensor.step(None)
                sweep_tmp(TMP_DIR)
            except Exception as e:      # датчик не должен падать из-за одного такта
                log(f"work-watch: ошибка такта: {e!r}")

    sensor.save()
    if watcher is not None:
        watcher.close()
    log("work-watch: датчик остановлен")


if __name__ == "__main__":
    main()
