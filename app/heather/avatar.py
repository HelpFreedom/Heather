"""Её портрет для маленьких кружков интерфейса (веер, шапка чата, пузырь, лента).

Раньше в кружок 28–58 px отдавался весь портрет 640×640, и уменьшал его сам WebKit — в 11–23
раза, без сглаживания: лицо выходило зернистым, «сжатым». Теперь портрет заранее обрезается
ближе к лицу и уменьшается хорошим фильтром ровно до размера кружка × factor (2 для экрана
компьютера, 4 для телефона), так что браузеру остаётся только поделить пополам.
"""

from __future__ import annotations

import base64
import io
import logging
from pathlib import Path

log = logging.getLogger("heather.avatar")

SIZES = {"s": 28, "m": 46, "l": 58}      # px в интерфейсе: лента, шапка и пузырь, веер
CROP = 0.80                              # сторона квадрата от меньшей стороны портрета
CENTER_Y = 0.44                          # лицо — чуть выше середины
_cache: dict[tuple, dict[str, str]] = {}


def face(img):
    """Квадрат вокруг лица (не вплотную: волосы и шея остаются)."""
    w, h = img.size
    side = max(1, int(min(w, h) * CROP))
    x0 = min(max(w // 2 - side // 2, 0), w - side)
    y0 = min(max(int(h * CENTER_Y) - side // 2, 0), h - side)
    return img.crop((x0, y0, x0 + side, y0 + side))


def uris(src: Path, factor: int = 2) -> dict[str, str]:
    """{"s"|"m"|"l": data-URI}. Пусто, если портрет не читается или нет Pillow — тогда
    интерфейс берёт полный портрет, как раньше."""
    try:
        key = (str(src), src.stat().st_mtime_ns, factor)
    except OSError:
        return {}
    if key in _cache:
        return _cache[key]
    out: dict[str, str] = {}
    try:
        from PIL import Image
        with Image.open(src) as im:
            sq = face(im.convert("RGB"))
        for name, px in SIZES.items():
            side = min(px * factor, sq.size[0])
            buf = io.BytesIO()
            sq.resize((side, side), Image.LANCZOS).save(buf, "JPEG", quality=93, subsampling=0)
            out[name] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as e:  # noqa: BLE001 — портрет не повод ронять окно
        log.warning("маленький портрет не собрался: %s", e)
        return {}
    _cache.clear()
    _cache[key] = out
    return out
