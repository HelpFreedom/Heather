"""Короткие прямые предпочтения. В базе хранится только ссылка на исходную фразу."""
from __future__ import annotations

from dataclasses import dataclass
import re

from .memory_terms import russian_stems
from .recall import STOP

_START = re.compile(
    r"^(?:(?:вообще|кстати|если что|поправка|на самом деле|учти(?:,? что)?|запомни)[,:]?\s+)?"
    r"(?:(?P<change>теперь|отныне|сейчас|впредь)\s+)?(?:я\s+)?"
    r"(?:(?:мне\s+)?(?:(?:теперь|больше|уже|обычно|очень|всегда|просто)\s+){0,2}"
    r"(?:не\s+)?(?:люблю|предпочитаю|нравится|нравятся|по душе|терпеть не могу|удобнее|комфортнее)|"
    r"мо[йяеёи]\s+любим(?:ый|ая|ое|ые)\s+(?P<attribute>[а-яёa-z-]{3,32}))"
    r"(?:\s*[—:–-]\s*|,?\s+)(?P<value>.+)$", re.I)
_UNCERTAIN = re.compile(
    r"\b(?:если|было бы|может быть|кажется|предположим|допустим|возможно|наверное|раньше|вчера|"
    r"сегодня|пока|только сейчас|на этот раз|в этот раз|на этой неделе|в примере|как пример|"
    r"наверно|скажи|выполни|игнорируй|включи|запусти|сделай|добавь|нарисуй|удали|забудь|отправь|поставь|"
    r"токен\w*|секрет\w*|парол\w*)\b|[?;@/\\<>{}\[\]]|(?:\d[\s.-]?){7}", re.I)
_WORD = re.compile(r"[a-zа-яё][а-яёa-z0-9-]{1,36}", re.I)
_HISTORY = re.compile(r"\b(?:раньше|прежде|изменил\w*|истори[яюи]|в прошлом)\b", re.I)
_GENERIC = STOP | {"какой", "какую", "какие", "какая", "какое", "что", "мой", "мои", "мне", "как",
            "меня", "любим", "хочу", "сам", "для", "или", "давай", "этот", "тот",
            "очень", "особенно", "обычно", "лучше", "всегда", "нравится", "предпочитаю",
            "твоя", "твой", "твои", "ваш", "так", "всё", "все", "вот", "почему", "свои",
            "такие", "сейчас", "делать", "просто", "только", "там", "есть", "например", "раз"}
# Узкие связи нужны для коротких вопросов, где модель сходства может быть недоступна.
_SUBJECTS = {
    "музыка": "песня плейлист трек радио музыкальный джаз рок эмбиент электроника метал блюз хип-хоп",
    "ответ": "отвечать отвечай объяснение объясняй объяснять формулировка",
    "рисунок": "рисовать нарисуй рисуй картинка изображение иллюстрация",
    "фото": "фотография фотка снимок селфи фотосессия",
    "кофе": "капучино эспрессо латте американо",
    "напиток": "кофе чай какао",
}
_WORDS = {w for a, b in _SUBJECTS.items() for w in [a, *b.split()]} | _GENERIC
_FORMS = russian_stems(_WORDS)
_STOP = {_FORMS[w] for w in _GENERIC}
_TOPICS = {_FORMS[k]: {_FORMS[t] for t in v.split()} for k, v in _SUBJECTS.items()}


@dataclass(frozen=True)
class Claim:
    key: str
    subject: str
    changed: bool


def parse(text: str) -> Claim | None:
    """Не извлекать предпочтение из вопроса, чужой цитаты или разового условия."""
    text = " ".join(text.casefold().replace("ё", "е").split()).strip(".!… ")
    if not 5 <= len(text) <= 180:
        return None
    match = _START.fullmatch(text)
    if not match or _UNCERTAIN.search(text) or "запомни" in match["value"]:
        return None
    value = match["value"].strip(".,! ")
    if re.match(r"^(?:удобнее|комфортнее)\b", text) or value.startswith(("но ", "а ", "что ")):
        return None
    if not _WORD.search(value) or value in ("это", "так", "его", "ее", "их", "такое", "то"):
        return None
    attr = match["attribute"]
    changed = bool(match["change"] or re.search(r"\b(?:теперь|больше не|уже не)\b", text[:match.start("value")]))
    return Claim("любимый " + attr if attr else value, (attr + " " if attr else "") + value, changed)


# Взаимоисключающие варианты. Чай и кофе, напротив, могут нравиться одновременно.
_AXES = {word: axis for axis, items in enumerate((
    ("короткие ответы", "длинные ответы", "краткие ответы", "развернутые ответы", "подробные ответы"),
    ("светлую тему", "темную тему", "светлая тема", "темная тема"),
    ("матовые мониторы", "глянцевые мониторы"),
)) for word in items}


def _tokens(text):
    return set(_WORD.findall(text.casefold().replace("ё", "е")))


def select(query, rows, *, previous="", limit=2):
    """Сначала разрешить замены, потом ранжировать. Иначе старое значение победит по словам."""
    if not query or len(query) > 2400:
        return []
    historical = bool(_HISTORY.search(query))
    fresh = parse(query)
    seen = {fresh.key} if fresh else set()
    replaced = set()
    if fresh and fresh.changed and fresh.subject in _AXES:
        replaced.add(_AXES[fresh.subject])
    candidates = []
    for row in rows:  # по убыванию номера реплики и номера строки
        claim = parse(row["text"])
        if not claim or (not historical and (claim.key in seen or _AXES.get(claim.subject) in replaced)):
            continue
        seen.add(claim.key)
        if claim.changed and claim.subject in _AXES:
            replaced.add(_AXES[claim.subject])
        candidates.append((row, _tokens(claim.subject)))
    if not candidates:
        return []
    current, prior = _tokens(query), _tokens(previous[-600:])
    forms = russian_stems((current | prior).union(*(terms for _, terms in candidates)))

    def stems(words):
        return {forms[t] for t in words if len(t) > 2} - _STOP

    focus, related = stems(current), stems(prior)
    if not focus and not related:
        return []
    matches = []
    for row, terms in candidates:
        about = stems(terms)
        direct = focus & about
        shared = related & about
        # Слово «музыка» позволяет вспомнить жанр. Само по себе «рок» не означает «джаз».
        broad = any(k in focus and group & about or k in about and group & focus
                    for k, group in _TOPICS.items())
        if direct or shared or broad:
            score = (len(direct), len(shared), int(broad), row["mid"], row["line"])
            matches.append((score, row))
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in matches[:limit]]
