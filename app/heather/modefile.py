"""heather/state/mode.json — режим чата для модулей (музыка встаёт на паузу в голосовом разговоре).

{"mode": "text|both|voice|walk|silence", "updated_at": <time.time()>, "voice_src": "pc|phone|null"}

Пишется атомарно (временный файл рядом + os.replace), права 0600. Ошибки записи не бросаются:
режим — подсказка модулям, приложение без неё живёт.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("heather.modefile")

INTERVAL = 60          # раз в минуту — обновить updated_at, пока приложение живо


def src_kind(voice_src: str | None) -> str | None:
    """brain.voice_src ("pc" или id телефона) → "pc" | "phone" | None."""
    if not voice_src:
        return None
    return "pc" if voice_src == "pc" else "phone"


def write(path: Path, mode: str, voice_src: str | None, now: float | None = None) -> bool:
    data = {"mode": mode, "updated_at": time.time() if now is None else now,
            "voice_src": src_kind(voice_src)}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(data, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)
        os.replace(tmp, path)
        return True
    except OSError as e:
        log.warning("mode.json не записался: %s", e)
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
