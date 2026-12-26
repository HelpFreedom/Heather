"""Связь инструментов с процессом оверлея: запрос в сокет и запуск оверлея по требованию."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from common import HERE, RUN_DIR, SOCK_PATH

START_WAIT = 8.0          # столько ждём, пока поднимется GTK


def request(msg: dict, sock_path: Path = SOCK_PATH, timeout: float = 3.0) -> dict | None:
    """Ответ оверлея или None, если он не запущен / не отвечает."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        s.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf or b"null")
        return resp if isinstance(resp, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        s.close()


def spawn_overlay() -> None:
    """Запустить оверлей отцепленным (--spawn: двойной fork). Промежуточный процесс выходит
    сразу, и мы его дожидаемся; сам оверлей усыновляет systemd — после выхода он не
    повиснет зомби у долгоживущего сервера инструментов."""
    RUN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = open(RUN_DIR / "overlay.log", "w")
    try:
        p = subprocess.Popen([sys.executable, str(HERE / "overlay.py"), "--spawn"], cwd=str(HERE),
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True, env=dict(os.environ, GDK_BACKEND="wayland"))
    finally:
        log.close()
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


class OverlayClient:
    def __init__(self, request=request, spawn=spawn_overlay, sleep=time.sleep,
                 clock=time.monotonic, start_wait: float = START_WAIT):
        self.request = request
        self.spawn = spawn
        self.sleep = sleep
        self.clock = clock
        self.start_wait = start_wait

    def running(self) -> bool:
        return self.request({"op": "ping"}) is not None

    def send(self, msg: dict, start: bool = False) -> dict | None:
        """None — оверлей не запущен (и start=False) или не поднялся."""
        r = self.request(msg)
        if r is not None or not start:
            return r
        try:
            self.spawn()
        except OSError:
            return None
        end = self.clock() + self.start_wait
        while self.clock() < end:
            self.sleep(0.15)
            r = self.request(msg)
            if r is not None:
                return r
        return None
