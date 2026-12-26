"""Снимки экрана (grim) и поиск текста на них (tesseract).

Снимок всегда в масштабе 1:1 к логическим пикселям экрана и с известным началом: пиксель (px, py)
снимка — это точка экрана (x0 + px, y0 + py). Хизер так переводит «что видно» в «куда нажать»,
а OCR (распознавание текста) даёт готовые координаты кнопок и надписей.
"""

from __future__ import annotations

import re
import subprocess
import time
import unicodedata
from pathlib import Path

OCR_LANGS = "rus+eng"
_SHOT_TIMEOUT = 20
_OCR_TIMEOUT = 90


class ScreenError(Exception):
    """Снимок или распознавание не получились."""


def _run(cmd: list[str], timeout: int) -> bytes:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise ScreenError(f"нет программы {cmd[0]}") from None
    except subprocess.TimeoutExpired:
        raise ScreenError(f"{cmd[0]} не ответила за {timeout} с") from None
    if r.returncode != 0:
        raise ScreenError(f"{cmd[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout


def image_size(path: Path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def shot(path: Path, region: tuple[int, int, int, int] | None = None,
         monitor: str | None = None) -> tuple[int, int]:
    """Снимок области экрана (x, y, ширина, высота) или монитора; без того и другого — всего
    холста. Возвращает размер картинки."""
    cmd = ["grim", "-s", "1", "-t", "jpeg", "-q", "88"]
    if region:
        x, y, w, h = region
        cmd += ["-g", f"{x},{y} {w}x{h}"]
    elif monitor:
        cmd += ["-o", monitor]
    path.parent.mkdir(parents=True, exist_ok=True)
    _run(cmd + [str(path)], _SHOT_TIMEOUT)
    return image_size(path)


def norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower().replace("ё", "е")
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def ocr(image: Path, langs: str = OCR_LANGS) -> list[dict]:
    """Слова с рамками (в пикселях снимка): [{text, x, y, w, h, conf}]."""
    out = _run(["tesseract", str(image), "stdout", "-l", langs, "--psm", "11", "tsv"],
               _OCR_TIMEOUT).decode("utf-8", "replace")
    words = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 12 or parts[0] != "5":
            continue                      # 5 — слово; остальное — блоки, строки, пустое
        try:
            x, y, w, h = (int(parts[i]) for i in (6, 7, 8, 9))
            conf = float(parts[10])
        except ValueError:
            continue
        text = parts[11].strip()
        if text and norm(text) and conf >= 30:
            words.append({"text": text, "x": x, "y": y, "w": w, "h": h, "conf": round(conf)})
    return words


def find(words: list[dict], query: str, origin: tuple[int, int] = (0, 0),
         limit: int = 20) -> list[dict]:
    """Где на снимке написано это (слово или несколько слов подряд). Координаты — экрана:
    origin — левый верхний угол снимка на экране."""
    q = norm(query)
    if not q:
        return []
    toks = q.split()
    hay = [norm(w["text"]) for w in words]
    spans: list[tuple[int, int, int]] = []      # (начало, конец, точность: 2 — точно, 1 — начало слова)
    for i in range(len(hay)):
        for n, qt in enumerate(toks):
            if i + n >= len(hay):
                break
            h = hay[i + n]
            exact = h == qt
            start = len(qt) >= 3 and h.startswith(qt)
            if not (exact or start):
                break
            if n == len(toks) - 1:
                spans.append((i, i + n, 2 if exact else 1))
    if len(toks) > 1:                           # фраза: берём только точные вхождения
        exact = [s for s in spans if s[2] == 2]
        spans = exact or spans
    seen, out = set(), []
    for a, b, score in sorted(spans, key=lambda s: (-s[2], s[0])):
        key = (words[a]["x"], words[a]["y"], words[b]["x"] + words[b]["w"])
        if key in seen:
            continue
        seen.add(key)
        x0 = min(w["x"] for w in words[a:b + 1])
        y0 = min(w["y"] for w in words[a:b + 1])
        x1 = max(w["x"] + w["w"] for w in words[a:b + 1])
        y1 = max(w["y"] + w["h"] for w in words[a:b + 1])
        out.append({"text": " ".join(w["text"] for w in words[a:b + 1]),
                    "x": origin[0] + (x0 + x1) // 2, "y": origin[1] + (y0 + y1) // 2,
                    "box": [origin[0] + x0, origin[1] + y0, x1 - x0, y1 - y0],
                    "exact": score == 2})
        if len(out) >= limit:
            break
    return out


def cleanup(dir_: Path, keep_sec: int = 2 * 3600, clock=time.time) -> int:
    """Убрать старые снимки (она смотрит на них сразу; надолго они не нужны)."""
    removed = 0
    try:
        entries = list(dir_.iterdir())
    except OSError:
        return 0
    for p in entries:
        try:
            if p.is_file() and clock() - p.stat().st_mtime > keep_sec:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def stamp(clock=time.time) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(clock()))
