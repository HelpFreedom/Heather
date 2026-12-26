"""Общее для point-overlay: пути, запись экрана, цвета, похожее на секреты.

Только стандартная библиотека: этот файл импортируют и инструменты, и процесс оверлея.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP_DIR = HERE / "tmp"            # снимки (живут 2 минуты)
STATE_DIR = HERE / "state"        # лимит частоты снимков, сведения о последнем снимке
# сокет, замок и pid процесса оверлея (переменная окружения — только для тестов)
RUN_DIR = Path(os.environ.get("POINT_OVERLAY_RUN_DIR") or HERE / "run")
SOCK_PATH = RUN_DIR / "overlay.sock"
LOCK_PATH = RUN_DIR / "overlay.lock"
PID_PATH = RUN_DIR / "overlay.pid"
WAL_COLORS = Path.home() / ".cache" / "wal" / "colors.json"

RECORDERS = {"wf-recorder", "wl-screenrec", "gpu-screen-recorder"}
MONITOR_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def boottime() -> float:
    """Часы, которые идут и во сне машины (в отличие от monotonic): таймер автоскрытия
    после пробуждения сразу видит, что время вышло."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def is_recording(runtime_dir: str | None = None, proc: str = "/proc") -> bool:
    """Идёт ли запись экрана: pid-файл Super+R ($XDG_RUNTIME_DIR/screenrec.pid) указывает
    на живой рекордер или в /proc есть процесс-рекордер."""
    runtime_dir = runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    try:
        pid = Path(runtime_dir, "screenrec.pid").read_text().split()[0]
        if pid.isdigit() and Path(proc, pid, "comm").read_text().strip() in RECORDERS:
            return True
    except (OSError, IndexError):
        pass
    try:
        entries = os.listdir(proc)
    except OSError:
        return False
    for e in entries:
        if not e.isdigit():
            continue
        try:
            if Path(proc, e, "comm").read_text().strip() in RECORDERS:
                return True
        except OSError:
            continue
    return False


def clean_text(s, limit: int) -> str:
    """Короткая строка для экрана: без управляющих символов, пробелы схлопнуты, длина ≤ limit."""
    t = " ".join(_CTRL.sub(" ", str(s if s is not None else "")).split())
    if len(t) > limit:
        t = t[:limit - 1].rstrip() + "…"
    return t


# ---------------------------------------------------------------- цвета

NAMED = {
    "red": "#ff3b3b", "красный": "#ff3b3b",
    "orange": "#ff9a1f", "оранжевый": "#ff9a1f",
    "yellow": "#ffe14d", "жёлтый": "#ffe14d", "желтый": "#ffe14d",
    "green": "#3dff7a", "зелёный": "#3dff7a", "зеленый": "#3dff7a",
    "cyan": "#2ee6ff", "голубой": "#2ee6ff",
    "blue": "#4d8dff", "синий": "#4d8dff",
    "magenta": "#ff3df2", "пурпурный": "#ff3df2",
    "pink": "#ff3d8b", "розовый": "#ff3d8b",
    "white": "#ffffff", "белый": "#ffffff",
}
FALLBACK_COLOR = "#ff3d8b"       # ярко-розовый: заметен и в тёмной, и в светлой игре
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def parse_color(value) -> tuple[float, float, float] | None:
    """'#rrggbb', 'rrggbb' или имя цвета → (r, g, b) в 0..1. Непонятное → None."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    v = NAMED.get(v, v)
    m = _HEX_RE.match(v)
    if not m:
        return None
    h = m.group(1)
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _vividness(rgb) -> float:
    mx, mn = max(rgb), min(rgb)
    sat = 0.0 if mx == 0 else (mx - mn) / mx
    return sat * mx


def wal_color(path: Path = WAL_COLORS) -> tuple[float, float, float]:
    """Самый яркий насыщенный цвет из палитры pywal (color1–color6, color9–color14).
    Если палитра тусклая или её нет — запасной яркий цвет."""
    try:
        colors = json.loads(Path(path).read_text("utf-8")).get("colors", {})
    except (OSError, ValueError, AttributeError):
        colors = {}
    best, score = None, 0.0
    for k in (1, 2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 14):
        rgb = parse_color(colors.get(f"color{k}")) if isinstance(colors, dict) else None
        if rgb is None:
            continue
        s = _vividness(rgb)
        if s > score:
            best, score = rgb, s
    if best is None or score < 0.45:
        return parse_color(FALLBACK_COLOR)
    # чуть поднять яркость: палитра обоев бывает приглушённой, а стрелка должна бросаться в глаза
    mx = max(best)
    k = min(1.0 / mx, 1.25) if mx > 0 else 1.0
    return tuple(min(1.0, c * k) for c in best)


# ---------------------------------------------------------------- похожее на секреты
# (по образцу work-watch: лучше скрыть лишнее, чем пропустить ключ)

_KNOWN = re.compile(r"""(?x)
    (?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}
  | \bgh[pousr]_[A-Za-z0-9]{20,}
  | \bgithub_pat_[A-Za-z0-9_]{20,}
  | \bglpat-[A-Za-z0-9_\-]{20,}
  | \bxox[abprs]-[A-Za-z0-9\-]{10,}
  | \b(?:AKIA|ASIA)[0-9A-Z]{16}\b
  | \bAIza[0-9A-Za-z_\-]{30,}
  | \b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}
  | \bhf_[A-Za-z0-9]{30,}
  | \bnpm_[A-Za-z0-9]{30,}
  | \beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}
  | (?<!\d)\d{8,10}:[A-Za-z0-9_\-]{35}(?![A-Za-z0-9_\-])
  | -----BEGIN[A-Z0-9 ]*PRIVATE\sKEY-----
""")
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+([A-Za-z0-9._~+/\-]{12,}=*)")
_URL_CRED = re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:([^\s@/]+)@")
_LABELS = (r"(?:password|passwd|passphrase|pass|pwd|secret|token|api[_\-]?key|apikey|"
           r"access[_\-]?key|secret[_\-]?key|private[_\-]?key|client[_\-]?secret|"
           r"auth[_\-]?token|access[_\-]?token|refresh[_\-]?token|credentials?|"
           r"пароль|пароля|секрет|токен|ключ(?:\s+api)?|api\s+ключ)")
_KV = re.compile(rf"(?i)\b{_LABELS}\b[\"']?\s*(?::|=>|=)\s*[\"']?([^\s\"',;]{{3,}})")
_CLI = re.compile(r"(?i)(?<![A-Za-z0-9])--?(?:password|passwd|pass|token|secret|api[\-_]?key|"
                  r"auth[\-_]?token)[= ]+(\S+)")
_OTP = re.compile(r"(?i)\b(?:код\w*|code|pin|пин|otp|cvv|cvc|2fa)\b[^\n\d:=]{0,25}[:=—-]\s*"
                  r"(\d(?:[ \-]?\d){3,7})(?!\d)")
_CARD = re.compile(r"(?<![\d\-])(?:\d[ \-]?){12,18}\d(?![\d])")
_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_BLOB = re.compile(r"(?<![A-Za-z0-9_+=/\-])[A-Za-z0-9_+=/\-]{24,}(?![A-Za-z0-9_+=/\-])")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _entropy(s: str) -> float:
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def _is_card(s: str) -> bool:
    d = re.sub(r"\D", "", s)
    return 13 <= len(d) <= 19 and _luhn(d)


def _is_hex(s: str) -> bool:
    return bool(re.search(r"\d", s) and re.search(r"[a-fA-F]", s))


def _is_blob(s: str) -> bool:
    classes = sum(bool(re.search(p, s)) for p in (r"[a-z]", r"[A-Z]", r"\d"))
    return classes == 3 and _entropy(s) >= 3.5


# (выражение, номер группы со значением, дополнительная проверка)
_RULES = [
    (_KNOWN, 0, None), (_BEARER, 1, None), (_URL_CRED, 1, None), (_KV, 1, None),
    (_CLI, 1, None), (_OTP, 1, None), (_CARD, 0, _is_card), (_HEX, 0, _is_hex),
    (_BLOB, 0, _is_blob),
]


def secret_spans(text: str) -> list[tuple[int, int]]:
    """Участки строки (начало, конец), похожие на пароль, ключ, токен, код или номер карты."""
    spans: list[tuple[int, int]] = []
    if not text:
        return spans
    for rx, grp, check in _RULES:
        for m in rx.finditer(text):
            val = m.group(grp)
            if not val or (check and not check(val)):
                continue
            spans.append(m.span(grp))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged
