"""Обработка служебных фрагментов ответа и повторов."""

from __future__ import annotations

import re


_LITERALS = re.compile(
    r"(?ms:^[ \t]{0,3}(?P<fence>`{3,}|~{3,})[^\n]*(?:\n|\Z).*?"
    r"(?:^[ \t]{0,3}(?P=fence)[ \t]*(?:\n|\Z)|\Z))"
    r"|`+[^`\n]*(?:`+|(?=\n|\Z))|«[^»\n]*(?:»|(?=\n|\Z))"
    r"|“[^”\n]*(?:”|(?=\n|\Z))|\"[^\"\n]*(?:\"|(?=\n|\Z))"
    r"|!?\[[^\]\n]*\](?:\(https?://[^\s)]+\))|(?i:\[img:)[^\]\n]*\]|https?://[^\s<>]+"
    r"|\[[a-zA-Z][a-zA-Z '-]{0,65}\]|^[ \t]*>[^\n]*", re.M)
_CJK_RANGE = r"\u3041-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
_CJK = re.compile(f"[{_CJK_RANGE}]+")
_CJK_FRAGMENT = re.compile(rf"(?P<stray>(?<!\w)[А-ЯЁ])?[{_CJK_RANGE}]+")
_RU = re.compile(r"[а-яё]", re.I)
_CJK_CONTEXT = re.compile(
    r"на\s+(?:китайском|японском)|иероглиф|пиньин|кандзи|катакан|хираган|на языке оригинал"
    r"|оригинальн\w*\s+(?:написан|назван|текст)", re.I)
_FOREIGN_REPLY = re.compile(
    r"(?:ответь|напиши|составь|переведи|выведи)\b[^.!?\n]{0,90}\bна\s+"
    r"(?:английск|китайск|японск|корейск|немецк|французск|"
    r"испанск|итальянск|арабск|турецк|украинск|белорусск)(?:ом|ий)\b"
    r"|(?:answer|write|reply)\b[^.!?\n]{0,90}\bin\s+(?:english|chinese|japanese|korean|german|french)\b",
    re.I)
_SOURCE_HEADING = re.compile(
    r"(?im)^(?P<lead>[ \t]*(?:#{1,6}[ \t]+)?)(?:\*{1,2})?"
    r"(?:sources(?:[ \t]+and[ \t]+further[ \t]+reading)?|references)(?:\*{1,2})?"
    r"(?:[ \t]*[:：](?:\*{1,2})?(?:[ \t]*[–—-])?|(?=[ \t]*$))"
    r"(?=[ \t]*(?:\[|https?://|$))")
_SPOKEN_SOURCE_HEAD = re.compile(r"(?im)^[ \t]*(?:#{1,6}[ \t]+)?На что я опиралась[ \t]*:[ \t]*")
_LINK_ONLY = re.compile(r"\[[^\]\n]+\]\(https?://[^\s)]+\)|https?://[^\s<>]+", re.I)


def cjk_requested(text: str) -> bool:
    if re.search(r"\b(?:без|убери|перестань|не (?:на |надо|хочу|вставляй|пиши|используй|отвечай|добавляй))"
                 r"[^.!?\n]{0,55}(?:иероглиф|китайск|японск)", text, re.I):
        return False
    return bool(_CJK.search(text) or _CJK_CONTEXT.search(text))


def foreign_reply_requested(text: str) -> bool:
    for match in _FOREIGN_REPLY.finditer(text):
        before = text[max(0, match.start() - 32):match.start()]
        if re.search(r"\b(?:не|не надо|не нужно|никогда не|do not|don't)\s*$", before, re.I):
            continue
        if not re.search(r"\b(?:не\s+на|а не|не переводи|не пиши|не отвечай|not in)\b", match[0], re.I):
            return True
    return False


# Replace interjections only in prose. Voice directives, literal examples and identifiers are data.
_EMOTIONS = {
    "oh no": "ой нет", "wow": "ого", "thank you": "спасибо", "yep": "да",
    "nope": "нет", "oops": "ой", "yes please": "да, пожалуйста", "finally": "наконец-то",
    "oh wow": "вот это да", "great": "отлично", "thanks": "спасибо",
    "哈哈": "ха-ха", "嗯": "хм", "对不起": "прости", "谢谢": "спасибо",
}
_EMOTIVE = re.compile(r"(?<![\w./@#-])(?:" + "|".join(map(re.escape, sorted(_EMOTIONS, key=len, reverse=True)))
                       + r")(?![\w/@-]|\.[a-z])", re.I)
_NAMED = re.compile(
    r"(?:компания|названи[ея]|групп[ауые]|бренд|фильм|слово|трек(?:а|ом)?|песн[яюеи]|игр[ау]|термин|"
    r"слова|альбом[ае]?|сингл|исполнитель|послушай|слушаю|включи(?:ла)?|поставь|играет)\s+$", re.I)
_TITLE_LIST = re.compile(r"(?:[A-Z][a-z0-9'-]*\s+){1,8}(?:и|или|and)\s+$")
_ELONGATED = re.compile(r"(?<![\w./@#-])(?:no{3,}|wo+w{2,}|aw{4,}|ya{2,}y+|oo+ps+)(?![\w/@-])", re.I)
# A word with an unknown meaning is not safely disposable. Only known nonverbal artifacts are noise.
_NOISE = {"表情", "表情包", "语气", "情绪", "笑哭"}


def _emotional(match):
    raw = match[0]
    prefix = match.string[max(0, match.start() - 140):match.start()]
    if (_NAMED.search(prefix) or raw == "WoW"
            or raw.istitle() and _TITLE_LIST.search(prefix)
            or raw.istitle() and re.match(r" [A-Z][a-z]", match.string[match.end():match.end() + 4])):
        return raw
    # Не вырывать отдельное слово из нераспознанной фразы. Переводчик
    # получит её целиком, без соседних русских предложений и имён файлов.
    if raw.isascii() and (re.search(r"[a-zA-Z][ \t]+$", prefix)
                          or re.match(r"[ \t]+[a-zA-Z]", match.string[match.end():])):
        return raw
    if match.re is _ELONGATED:
        text = {"n": "не-е-ет", "a": "ой", "w": "ух ты", "y": "ура", "o": "ой"}[raw[0].lower()]
    else:
        text = _EMOTIONS[raw.casefold()]
    before = match.string[:match.start()].rstrip(" \t")
    return text.capitalize() if raw[0].isupper() or not before or before[-1] in ".!?…\n" else text


def _clean_line(line: str) -> str:
    if not _CJK.search(line):
        return line

    def remove_artifact(match: re.Match) -> str:
        left = line[:match.start()]
        if _NAMED.search(left):
            return match[0]
        stray = match["stray"] or ""
        token = match[0][len(stray):]
        if token in _NOISE:
            return stray if stray in ("Я", "В", "К", "С", "И", "А", "О", "У") else ""
        # Some models omit spaces around the inserted token, e.g. «я不 хочу».
        word = _EMOTIONS.get(token)
        if word:
            gap = " " if stray or left and left[-1].isalpha() else ""
            tail = " " if line[match.end():match.end()+1].isalpha() else ""
            return stray + gap + word + tail
        return match[0]

    clean = _CJK_FRAGMENT.sub(remove_artifact, line)
    if clean == line:
        return line
    return re.sub(r" +(?=[,.!?…])", "", re.sub(r"(?<=\S) {2,}", " ", clean))


def _prose(text: str, sources: bool, russian: bool, line_start: bool, cjk_ok: bool) -> str:
    if sources:
        text = _SOURCE_HEADING.sub(lambda m: m["lead"] + "На что я опиралась:"
                                   if line_start or m.start() else m[0], text)
    if russian:
        text = _ELONGATED.sub(_emotional, text)
        text = _EMOTIVE.sub(lambda m: m[0] if cjk_ok and _CJK.search(m[0]) else _emotional(m), text)
    if russian and not cjk_ok and _CJK.search(text):
        text = "".join(_clean_line(line) for line in text.splitlines(keepends=True))
    return text


def prose_ranges(text: str, *, caption=False):
    """Фрагменты, где допустима правка речи. Путь и синтаксис метки остаются побайтно теми же."""
    pos = 0
    for match in _LITERALS.finditer(text):
        if pos < match.start():
            yield pos, match.start()
        raw = match[0]
        if not caption and raw.lower().startswith("[img:") and "|" in raw:
            start = match.start() + raw.index("|") + 1
            for left, right in prose_ranges(text[start:match.end()-1], caption=True):
                yield start + left, start + right
        elif (raw.startswith(("«", "“", '"')) and _RU.search(raw)
              and not re.search(r"(?:цитат\w*|дословно|слова|оригинал|названи\w*|написал\w*|сказал\w*)[ :—]*$",
                                text[max(0, match.start() - 40):match.start()], re.I)):
            # Кавычки вокруг собственной русской реплики не скрывают междометия.
            if raw.endswith(("»", "”", '"')):
                yield match.start() + 1, match.end() - 1
        pos = match.end()
    if pos < len(text):
        yield pos, len(text)


def public_answer(text: str, options: dict, *, cjk_ok: bool = False) -> str:
    sources = bool(options.get("ru_sources") and _SOURCE_HEADING.search(text))
    russian = bool(options.get("ru_prose") and
                   (not cjk_ok and _CJK.search(text) or _EMOTIVE.search(text) or _ELONGATED.search(text)))
    if not sources and not russian:
        return text
    parts = []
    pos = 0
    for start, end in prose_ranges(text):
        parts.append(text[pos:start])
        parts.append(_prose(text[start:end], sources, russian, not start or text[start-1] == "\n", cjk_ok))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def spoken_answer(text: str, options: dict) -> str:
    """Озвучиваем реплику, а список ссылок остаётся в чате."""
    if options.get("ru_sources") and (heading := _SPOKEN_SOURCE_HEAD.search(text)):
        rest = text[heading.end():]
        if _LINK_ONLY.search(rest) and not _LINK_ONLY.sub("", rest).strip(" \n\t.,;–-•0123456789)"):
            return text[:heading.start()].rstrip()
    return text

# Последнее предложение-подпись: «Я рядом.», «Я здесь, хозяин.», «Я тут. 🖤»
STAMP_END = re.compile(
    r"(?:^|(?<=[.!?…»)\n]))\s*(?:Я|я)\s+(?:рядом|здесь|тут|с тобой)(?:,\s*хозяин)?\s*[.!…]*"
    r"\s*(?:🖤\s*)?$")
SENT = re.compile(r"[^.!?…\n]+[.!?…]*")

# Служебный отчёт — это сообщение о состоянии куба, музыки и таймеров или обещание ими заняться,
# когда хозяин об этом не спрашивал: «куб снова крутится», «музыка играет дальше», «куб и музыку
# остановлю сама». Разговор о музыке вообще («включить что-нибудь?») сюда не попадает.
_OBJ = r"(?:куб(?:ик)?\w{0,2}|музык\w{1,2}|радио|таймер\w{0,2})"
SERVICE = re.compile(
    rf"\bкуб(?:ик)?\w{{0,2}}\b[^.!?…\n]{{0,25}}\b(?:крутится|запущен|остановлен|стоит)\b"
    rf"|\bмузык\w{{1,2}}\b[^.!?…\n]{{0,25}}\b(?:играет|на паузе|продолжа\w+|снова)\b"
    rf"|\bрадио\b[^.!?…\n]{{0,15}}\b(?:включено|работает|играет)\b"
    rf"|\b{_OBJ}\b[^.!?…\n]{{0,45}}\b(?:остановлю|включу|верну|запущу|поставлю|сниму)\b"
    rf"|\b(?:остановила|включила|вернула|запустила|поставила|сняла)\b[^.!?…\n]{{0,30}}\b{_OBJ}\b"
    rf"|\bпроверила\b[^.!?…\n]{{0,20}}\bзвук\b", re.I)
# Хозяин сам спросил или попросил (в этой или прошлой реплике), либо укладывает спать (тогда она
# по правилам отчитывается, что остановила) — это ответ, а не отчёт
ASKED = re.compile(r"куб|музык|радио|плеер|трек|песн|альбом|дорожк|таймер|напомн|включ|выключ|"
                   r"останов|постав|запус|завед|завод|верни|восстанов|продли|играет|громк|тише|"
                   r"слуша|спать|засыпа|усыпля|сон\b|почему|зачем|что случилось|что значит|"
                   r"модул|сводк", re.I)


def strip_ending(text: str) -> tuple[str, bool]:
    """Срезать концовку-штамп. Только если до неё есть другой текст: «Ты тут?» — «Я тут.» — это
    ответ, а не подпись."""
    t = text.rstrip()
    m = STAMP_END.search(t)
    if not m or not t[:m.start()].strip():
        return text, False
    return t[:m.start()].rstrip(), True


def service_talk(text: str, asked: str) -> str:
    """Предложение со служебным отчётом, о котором хозяин не спрашивал ("" — такого нет).
    asked — его последние реплики (эта и предыдущая)."""
    if ASKED.search(asked or ""):
        return ""
    for m in SENT.finditer(_plain(text)):
        s = m.group(0).strip()
        if not s.endswith("?") and SERVICE.search(s):
            return s[:200]
    return ""


def _plain(text: str) -> str:
    """Без кода и меток картинок: в них «играет» и «включить» — не её слова."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", " ", text)
    return re.sub(r"\[img:[^\]]*\]", " ", text)


def _ends_with_question(t: str) -> bool:
    return bool(re.search(r"\?\s*(?:🖤\s*)?$", t.strip()))


def _says_owner(t: str) -> bool:
    return bool(re.search(r"\bхозяин\b", t, re.I))


def streaks(recent: list[str], need: int = 3) -> list[str]:
    """Привычки, которые идут подряд в её последних ответах (новые в конце списка)."""
    last = [t for t in recent if t and t.strip()][-need:]
    if len(last) < need:
        return []
    out = []
    if all(_ends_with_question(t) for t in last):
        out.append(f"твои последние {need} ответа кончились вопросом — этот закончи без вопроса")
    if all(_says_owner(t) for t in last):
        out.append(f"в последних {need} ответах подряд есть «хозяин» — в этом обойдись без него")
    if all(re.match(r"\s*Хозяин\b", t) for t in last):
        out.append(f"последние {need} ответа начинались со слова «Хозяин» — начни иначе")
    return out


def day_stats(texts: list[str]) -> list[str]:
    """Её манера за день цифрами — для сна (только то, что стало привычкой)."""
    texts = [t for t in texts if t and t.strip()]
    n = len(texts)
    if n < 8:
        return []
    out = []
    for share, what in (
            (sum(map(_ends_with_question, texts)) / n, "кончались вопросом"),
            (sum(map(_says_owner, texts)) / n, "содержали слово «хозяин»"),
            (sum("🖤" in t for t in texts) / n, "содержали 🖤"),
            (sum(bool(re.match(r"\s*Хозяин\b", t)) for t in texts) / n,
             "начинались со слова «Хозяин»")):
        if share >= 0.5:
            out.append(f"{round(share * 100)} % твоих ответов за день {what}")
    return out
