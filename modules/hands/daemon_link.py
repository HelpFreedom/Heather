"""Связь с локальным процессом Heather."""

from __future__ import annotations

import json
import os
import socket


class DaemonError(Exception):
    """Демон недоступен или отказал."""


def ask(req: dict, timeout: float = 10.0, sock_path: str | None = None) -> object:
    path = sock_path or os.environ.get("HEATHER_SOCKET")
    if not path:
        raise DaemonError("демон Хизер недоступен: нет HEATHER_SOCKET")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    buf = b""
    try:
        s.connect(path)
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode())
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError as e:
        raise DaemonError(f"демон Хизер не отвечает: {e}") from None
    finally:
        s.close()
    try:
        resp = json.loads(buf or b"{}")
    except ValueError:
        resp = {}
    if not isinstance(resp, dict) or not resp.get("ok"):
        why = resp.get("result") if isinstance(resp, dict) else None
        raise DaemonError(f"демон Хизер отказал: {str(why)[:200]}")
    return resp.get("result")


def gate(asker=ask) -> dict:
    """{"locked": bool, "recording": bool, "away": bool}."""
    out = asker({"op": "gate"})
    if not isinstance(out, dict):
        raise DaemonError("демон Хизер не ответил на вопрос про экран")
    return out
