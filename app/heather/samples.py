"""memory/samples.md — её реплики, которым хозяин поставил 👍 или 👎.

В правилах и уроках у неё десятки «не делаю». Попасть в тон по живому примеру проще, чем по
списку запретов, поэтому программа сама собирает маленький файл образцов из реакций хозяина:
последние понравившиеся реплики и несколько не понравившихся. Файл горячий (подключён в
CLAUDE.md), короткий, переписывается только когда реакции изменились.
"""

from __future__ import annotations

import logging
import re
import time
import threading
from datetime import datetime
from pathlib import Path

from . import config
from .voice import display_text

log = logging.getLogger("heather.samples")

LIKES, DISLIKES = 8, 4
MAX_AGE_DAYS = 45
CLIP = 420
HEAD = """# Локальные оценки ответов

Автоматически собранные примеры с оценками. Учитывай обратную связь, избегай дословного повторения.
"""
EMPTY = "\nПока пусто: образцы появятся, когда он поставит 👍 или 👎 под твоими репликами.\n"


def _line(m: dict) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"\[img:[^\]]*\]", "", display_text(m["text"]))).strip()
    if len(text) > CLIP:
        text = text[:CLIP - 1].rstrip() + "…"
    first = {"initiative": " (написала первой)",
             "followup": " (дописала сама после паузы)"}.get(m.get("source"), "")
    return f"- {datetime.fromtimestamp(m['ts']):%d.%m}{first}: «{text}»"


def compose(reacted: list[dict], now: float | None = None) -> str:
    now = now or time.time()
    fresh = [m for m in reacted if now - m["ts"] < MAX_AGE_DAYS * 86400
             and len(display_text(m["text"]).strip()) >= 15]
    good = [m for m in fresh if m["reaction"] > 0][:LIKES]
    bad = [m for m in fresh if m["reaction"] < 0][:DISLIKES]
    if not good and not bad:
        return HEAD + EMPTY
    out = [HEAD]
    if good:
        out += ["## Зашло 👍", ""] + [_line(m) for m in good] + [""]
    if bad:
        out += ["## Не зашло 👎", ""] + [_line(m) for m in bad] + [""]
    return "\n".join(out)


_rebuild_lock = threading.Lock()


def rebuild(store, path: Path | None = None) -> bool:
    with _rebuild_lock:
        return _rebuild(store, path)


def _rebuild(store, path: Path | None = None) -> bool:
    """Переписать файл, если образцы изменились. True — переписан."""
    if config.DEV:
        return False
    path = path or (config.MEMORY / "samples.md")
    new = compose(store.reacted(60))
    try:
        if path.read_text("utf-8") == new:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(new, "utf-8")
    tmp.replace(path)
    log.info("samples.md обновлён")
    return True
