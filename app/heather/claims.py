"""Утверждения от первого лица. Подтверждения относятся только к текущему ходу."""
from __future__ import annotations

import re

from . import config, frame_spec, polish

_SAVE = re.compile(r"\b(?:записала (?:это |правило |урок )?(?:себе|в память|в правила|в уроки|в заметки)|"
                   r"сохранила (?:себе|в памяти|в память|правило|урок|наблюдение)|"
                   r"добавила (?:это )?в (?:память|правила|уроки)|запомнила (?:это|правило|навсегда))\b", re.I)
_CHECK = re.compile(r"\b(?:проверила|сверила|сравнила|перепроверила|открыла эталон)\b", re.I)
_FIX = re.compile(r"\b(?:исправила|починила|устранила ошибку|внесла правк[уи])\b", re.I)
_ONLY = re.compile(r"\b(?:поменяла|изменила|заменила|исправила|сменила|поправила)\s+"
                   r"(?:(?:в (?:н[её]м|ней|кадре|промп?те)|я) )?(?:только(?! что)|лишь|одну деталь)\b|"
                   r"\b(?:остальное|больше ничего) не (?:меняла|трогала)\b", re.I)
_SAME = re.compile(r"\b(?:дословно|без изменений|один в один|буква в букву|"
                   r"(?:тот же|тот самый|использовала|взяла|повторила) эталон|по (?:тому же )?эталону)\b", re.I)
_REFERENCE = re.compile(r"\b(?:эталон\w*|канон\w*|промп?т\w*)\b", re.I)
_VISUAL = re.compile(r"\b(?:лицо|сходство|похожесть|как выгляжу)\b", re.I)
_PROVIDER = re.compile(r"\b(?:модерац\w*|фильтр\w* (?:сервис\w*|провайдер\w*)|"
                       r"(?:сервис|провайдер|модель) (?:не пропустил\w*|отклонил\w*|заблокировал\w*))\b", re.I)
_LITERAL = re.compile(r"\b(?:вчера|тогда|позавчера|раньше|в прошлый раз|во сне|в рассказе|цитата|"
                      r"если бы|как будто|ты сказала|она|хотела бы|я бы)\b", re.I)
_UNSURE = re.compile(r"\b(?:не|не до конца|ещ[её] не|пока не|так и не)\s+$", re.I)
_SENTENCE = re.compile(r"(?:[^.!?…\n]|\.(?=\d))+(?:[.!?…]+|(?=\n|$))")
_RISK = re.compile(r"\b(?:записа|сохрани|запомни|добавила в|провери|сравни|перепровери|свери|"
                   r"исправи|почини|сменила|изменила|поменяла|заменила|дословно|эталон|модерац)", re.I)
_WRITERS = {"Write", "Edit", "MultiEdit"}
_READERS = {"Read", "WebSearch", "WebFetch", "Grep", "Glob", "mcp__heather__recall"}


def pending(text):
    return bool(_RISK.search(text))


def tracked(name):
    return name in _READERS or name in _WRITERS or name == "mcp__heather__remember_behavior"


def operation(name, args, spec):
    """Выделяем вид подтверждения, сами пути и аргументы не сохраняем."""
    if name in _WRITERS or name == "Read":
        path = args.get("file_path")
        if not isinstance(path, str) or not path:
            return ""
        try:
            file = (config.HOME / path).resolve()
        except (OSError, RuntimeError, ValueError):
            return ""
        if name in _WRITERS:
            return "memory" if file.is_relative_to(config.HOME / "memory") else "edit"
        if file.suffix == ".json" and file.is_relative_to(config.HOME / "media"):
            return "reference"
        return "read"
    if name == "mcp__heather__remember_behavior":
        return "memory"
    if name in _READERS or spec.get("effect") == "read" or name.endswith(("_status", "__recall")):
        return "read"
    return ""


def _asserted(pattern, sentence):
    return any(not _UNSURE.search(sentence[:m.start()]) and not re.match(r"\s+бы\b", sentence[m.end():], re.I)
               for m in pattern.finditer(sentence))


def check(text, ev):
    proofs = {kind for key, kind in ev.operations.items() if ev.calls[key][2] == "ok"}
    p = ev.portrait
    result = p.result if p else {}
    if p and p.feedback and "image" not in ev.state:
        result = p.last
    compared = bool(p and p.base and result)
    corrected_frame = bool(p and p.result and p.last and p.result != p.last)

    def correction(sentence):
        if sentence.endswith("?") or _LITERAL.search(sentence):
            return ""
        if (ev.local_hold or "image" in ev.state) and not ev.moderated and _asserted(_PROVIDER, sentence):
            if not ev.local_hold:
                return "Причина отказа не подтверждена. Сначала нужно проверить статус запроса."
            return ("Запрос остановлен локальной проверкой до отправки." if not ev.image_reserved else
                    "Часть запросов остановлена локально. Отказ модерации не подтверждён.")
        if _asserted(_SAVE, sentence) and not (ev.remembered or "memory" in proofs):
            return "Запись в память не подтверждена."
        only = _asserted(_ONLY, sentence)
        if only or (p or _REFERENCE.search(sentence)) and _asserted(_SAME, sentence):
            if not compared:
                return "Точные изменения не подтверждены."
            diff = frame_spec.changes(p.base, result)
            if diff != [] or only:
                return p.describe(result)
        if _asserted(_CHECK, sentence):
            if _VISUAL.search(sentence):
                return "По описанию нельзя подтвердить сходство на самом изображении."
            if _REFERENCE.search(sentence):
                if not (compared or "reference" in proofs and not re.search("сверила|сравнила", sentence, re.I)):
                    return "Сверку с эталоном подтвердить не могу."
            elif not (compared or {"read", "reference"} & proofs):
                return "Подтверждения проверки пока нет."
        if _asserted(_FIX, sentence):
            if _VISUAL.search(sentence) and p:
                return "По описанию нельзя подтвердить сходство на самом изображении."
            if p and re.search(r"кадр|фото|рисунк|картинк|изображени", sentence, re.I):
                if not corrected_frame:
                    return "Исправление кадра пока не подтверждено."
            elif not ({"memory", "edit"} & proofs or corrected_frame):
                return "Исправление пока не подтверждено."
        return ""

    def replace(match):
        raw = match[0]
        if note := correction(raw.strip()):
            return raw[:len(raw) - len(raw.lstrip())] + note
        return raw

    pieces, pos = [], 0
    for m in polish._LITERALS.finditer(text):
        literal = m[0]
        if literal.lower().startswith("[img:") and "|" in literal:
            path, caption = literal[:-1].split("|", 1)
            literal = path + "|" + _SENTENCE.sub(replace, caption) + "]"
        pieces.extend((_SENTENCE.sub(replace, text[pos:m.start()]), literal))
        pos = m.end()
    pieces.append(_SENTENCE.sub(replace, text[pos:]))
    return "".join(pieces)
