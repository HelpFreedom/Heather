"""Проверка формата локальных записей."""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

from . import config

# Лимит знаков на горячий файл. world.md не здесь: его верх пишет программа.
BUDGET = {"lessons.md": 6500, "open.md": 5500, "about-him.md": 9000, "us.md": 7000,
          "now.md": 900, "home.md": 2500}
LINE_MAX = 450                 # длиннее — это уже журнал, а не запись
STALE_DAYS_NOW = 1             # now.md: дата старше — план исполнен или устарел
STALE_DAYS_OPEN = 6            # open.md, «в работе»: все даты строки старше — проверить
PATH_REF = re.compile(r"`?((?:memory/|cold/|tmp/|diary/|rules/|modules/)[\w./\-]+\.(?:md|json|py|sh|txt))`?")
DATE = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?![\d.])")


def _dates(line: str, today: date) -> list[date]:
    out = []
    for d, m, y in DATE.findall(line):
        try:
            out.append(date(int(y) if y else today.year, int(m), int(d)))
        except ValueError:
            continue
    return out


def _short(line: str, n: int = 70) -> str:
    line = re.sub(r"\s+", " ", line).strip()
    return line if len(line) <= n else line[:n - 1].rstrip() + "…"


def lint(memory: Path | None = None, home: Path | None = None, today: date | None = None,
         prefs: dict | None = None) -> list[str]:
    """Список замечаний простыми словами (пустой — всё в порядке)."""
    memory = memory or config.MEMORY
    home = home or config.HOME
    today = today or datetime.now().date()
    prefs = prefs if prefs is not None else config.load_prefs()
    notes: list[str] = []
    for name, limit in BUDGET.items():
        path = memory / name
        try:
            text = path.read_text("utf-8")
        except OSError:
            continue
        if len(text) > limit:
            notes.append(f"{name}: {len(text)} знаков при лимите {limit} — сократи на "
                         f"{len(text) - limit}: исполненное и устаревшее убери, подробности "
                         f"перенеси в memory/cold/.")
        long = [ln for ln in text.splitlines() if len(ln) > LINE_MAX]
        for ln in long[:4]:
            notes.append(f"{name}: запись «{_short(ln)}» — {len(ln)} знаков (лимит {LINE_MAX}): "
                         f"оставь действующее одной-двумя фразами, историю правок убери.")
        if len(long) > 4:
            notes.append(f"{name}: ещё {len(long) - 4} слишком длинных записей.")
        seen = set()
        for ref in PATH_REF.findall(text):
            ref = ref.rstrip(".")
            if ref in seen:
                continue
            seen.add(ref)
            cands = [home / ref] + ([memory / ref] if ref.startswith("cold/") else [])
            if not any(c.exists() for c in cands):
                notes.append(f"{name}: ссылка на `{ref}` — такого файла нет: убери ссылку или "
                             f"запиши нужное в существующий файл.")
        section_open = True
        for ln in text.splitlines():
            if name == "open.md" and ln.startswith("## "):
                section_open = ln.lower().startswith("## в работе")   # «ждём его» стареет законно
            if not ln.lstrip().startswith("- "):
                continue
            ds = _dates(ln, today)
            if not ds:
                continue
            age = (today - max(ds)).days
            if name == "now.md" and age > STALE_DAYS_NOW:
                notes.append(f"now.md: «{_short(ln)}» — последняя дата здесь {max(ds):%d.%m}, она "
                             f"прошла: убери строку или обнови.")
            elif name == "open.md" and section_open and age > STALE_DAYS_OPEN:
                notes.append(f"open.md: «{_short(ln)}» — записи {age} дн.: если дело сделано, "
                             f"перенеси в «Закрыто» одной строкой; если ждём — сократи.")
        lim = prefs.get("initiative_limit")
        for ln in text.splitlines():           # только про реплики первой, не про лимиты модулей
            if not re.search(r"перв|инициатив", ln, re.I):
                continue
            for m in re.finditer(r"[Лл]имит\D{0,30}?(\d{1,2})\b", ln):
                if lim is not None and int(m.group(1)) != int(lim):
                    notes.append(f"{name}: написано «лимит {m.group(1)}» реплик первой, а в "
                                 f"настройках {lim} — поправь или убери число.")
    return notes


def budget_text() -> str:
    return ", ".join(f"{n} — {v}" for n, v in BUDGET.items())


if __name__ == "__main__":
    found = lint()
    print("\n".join(f"- {n}" for n in found) if found else "Память в порядке.")
