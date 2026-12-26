"""memory/world.md — мир вокруг неё (этап 6, по образцу WORLD.md у Ouroboros).

Верхний блок между метками «замер» пишет программа: мониторы, модули (что умеют, включены
ли), режим и голос, место на диске, версия Claude Code. Обновляется при запуске и после
установки/включения модуля, и только если факты правда изменились — чтобы git памяти не
засорялся одной датой. Всё, что ниже блока («Моя карта»), — её; программа этого не трогает.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from . import config, modules

log = logging.getLogger("heather.world")

WORLD = config.MEMORY / "world.md"
BEGIN = "<!-- автоматический обзор рабочего места -->"
END = "<!-- /замер -->"
STAMP = re.compile(r"^_Замер: .*_$", re.M)
TAIL_DEFAULT = ("\n## Моя карта\n\n"
                "(заметки о доступных инструментах и их назначении, "
                "особенности настройки)\n")


def _claude_version() -> str:
    try:
        out = subprocess.run([config.CLAUDE_BIN, "--version"], capture_output=True, text=True,
                             timeout=15).stdout.strip()
        return out.splitlines()[0] if out else "?"
    except (OSError, subprocess.SubprocessError):
        return "?"


def measure(outputs: list[dict], mode: str, voice: bool, claude_version: str,
            home_bytes: int, free_bytes: int, now: datetime | None = None) -> str:
    """Текст блока «Сейчас» (без меток)."""
    now = now or datetime.now()
    lines = ["## Сейчас", "", f"_Замер: {now:%d.%m.%Y %H:%M}_", ""]
    if outputs:
        lines.append("Мониторы:")
        for o in outputs:
            pos = o.get("name", "?")
            lines.append(f"- {pos}, {o.get('width')}×{o.get('height')}")
    mods = modules.installed()
    if mods:
        lines.append("")
        lines.append("Подключённые модули:")
        for m in mods:
            if m.get("error"):
                lines.append(f"- {m['name']} — не читается манифест: {m['error'][:80]}")
                continue
            state = "включён" if m.get("enabled") else "выключен"
            desc = re.sub(r"\s+", " ", m.get("description") or "").strip()
            if len(desc) > 110:         # файл горячий; подробности — list_modules и сами инструменты
                desc = desc[:109].rstrip() + "…"
            perms = modules.perms_text(m.get("permissions", []))
            lines.append(f"- {m['name']} ({state}; права: {perms}) — {desc}")
    else:
        lines.append("")
        lines.append("Модулей пока нет.")
    lines += ["",
              f"Режим: {mode}; голос (ElevenLabs): {'есть' if voice else 'нет ключа'}.",
              f"Моя папка: {_gb(home_bytes)}; свободно на диске: {_gb(free_bytes, step=10)}.",
              f"Claude Code: {claude_version}; модели: нервная система {config.MODEL_NERVES}, "
              f"я {config.MODEL_CHAT}, глубокое мышление {config.MODEL_DEEP}."]
    return "\n".join(lines)


def _gb(n: int, step: int = 1) -> str:
    """Грубо (чтобы файл не переписывался из-за каждого мегабайта)."""
    g = n / 1024 ** 3
    if g < 1:
        return "меньше 1 ГБ"
    return f"около {max(step, round(g / step) * step)} ГБ"


def compose(old: str, block: str) -> str:
    """Новый файл: заголовок, свежий блок, её часть — как была."""
    head = "# Мир вокруг меня\n\n"
    b, e = old.find(BEGIN), old.find(END)
    if 0 <= b < e and old.count(BEGIN) == 1 and old.count(END) == 1:
        before = old[:b]
        after = old[e + len(END):]
        return (before or head) + BEGIN + "\n" + block + "\n" + END + after
    # файла нет или метки сбиты: её текст сохраняется ниже блока целиком (без старых меток —
    # чтобы файл не рос от раза к разу)
    keep = "\n".join(ln for ln in old.splitlines() if ln.strip() not in (BEGIN, END)).strip()
    tail = ("\n\n## Моя карта\n\n" + keep + "\n") if keep else TAIL_DEFAULT
    return head + BEGIN + "\n" + block + "\n" + END + "\n" + tail


def _without_stamp(text: str) -> str:
    return STAMP.sub("", text)


def write(outputs: list[dict], mode: str, voice: bool, path: Path = WORLD) -> bool:
    """Обновить блок, если факты изменились. True — файл переписан."""
    if config.DEV:
        return False
    # сначала всё медленное (claude --version, размер папки), потом чтение и замена подряд —
    # чтобы её правка «Моей карты» не попала в окно между чтением и записью
    free = shutil.disk_usage(config.HOME).free
    from .media import folder_size
    block = measure(outputs, mode, voice, _claude_version(), folder_size(config.HOME), free)
    try:
        old = path.read_text("utf-8")
    except FileNotFoundError:
        old = ""
    new = compose(old, block)
    if _without_stamp(new) == _without_stamp(old):
        return False
    tmp = path.with_suffix(".tmp")
    tmp.write_text(new, "utf-8")
    tmp.replace(path)
    log.info("world.md: блок «Сейчас» обновлён")
    return True
