"""Общие заглушки для тестов heather-timers (не тест сам по себе)."""

from __future__ import annotations

import json
import os
import socket
import threading
from datetime import datetime

import sensor
from sensor import Notifier

sensor.log = lambda msg: None      # в тестах журнал датчика не нужен (в сквозном — свой процесс)

# 10.11.2026 14:05:00 по местному времени — опорная точка тестов
BASE = datetime(2026, 11, 10, 14, 5, 0).timestamp()


class Clock:
    def __init__(self, t: float = BASE):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class Mono:
    """Монотонные часы и CLOCK_BOOTTIME: во сне идёт только boot."""

    def __init__(self):
        self.mono = 1000.0
        self.boot = 1000.0

    def run(self, sec: float) -> None:
        self.mono += sec
        self.boot += sec

    def sleep(self, sec: float) -> None:
        self.boot += sec


class FakeNotifier(Notifier):
    """Логика паузы и повтора — настоящая, сокета нет: события складываются в список."""

    def __init__(self, ok: bool = True, sock_path: str | None = "/fake.sock", **kw):
        super().__init__(sock_path, **kw)
        self.ok = ok
        self.sent: list[dict] = []
        self.attempts = 0

    def send(self, kind, text, urgency, now, *, timers=None):
        if not self.ready(now):
            return False
        self.last_timers = timers
        self.attempts += 1
        self.next_at = now + (self.gap if self.ok else self.retry)
        if self.ok:
            self.sent.append({"kind": kind, "text": text, "urgency": urgency, "at": now})
        return self.ok


def cfg(enabled: bool = True, urgency: str = "high"):
    return lambda: {"enabled": enabled, "urgency": urgency, "broken": False,
                    "wake_enabled": True, "wake_quiet_from": "00:30", "wake_quiet_to": "08:00"}


class FakeDaemon:
    """Сокет управления как у демона Хизер (brain._ctl_conn): одна JSON-строка на соединение,
    одна строка ответа {"ok": true, "result": "принято"}."""

    def __init__(self, path: str, reply: dict | None = None):
        self.path = path
        self.reply = reply if reply is not None else {"ok": True, "result": "принято"}
        self.events: list[dict] = []
        self.got = threading.Event()
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(5)
        self.srv.settimeout(0.2)
        self.stop_flag = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self.stop_flag.is_set():
            try:
                conn, _ = self.srv.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                conn.settimeout(3)
                buf = b""
                try:
                    while not buf.endswith(b"\n"):
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                    self.events.append(json.loads(buf))
                    conn.sendall((json.dumps(self.reply, ensure_ascii=False) + "\n").encode())
                except (OSError, ValueError):
                    pass
                self.got.set()

    def close(self) -> None:
        self.stop_flag.set()
        self.thread.join(2)
        self.srv.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass
