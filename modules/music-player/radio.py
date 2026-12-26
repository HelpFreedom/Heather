"""Правила и ранжирование кандидатов музыкального радио.

Context использует локальные реакции, историю, ожидающие записи и текущий контекст.
Поиск и загрузка передаются извне. Радио 1.11.0 и автоматические плейлисты
создают Context с singles=True: отдельные треки и явная блокировка исполнителя.
Во всех автоматических источниках действует одно окно в семь суток.
"""

from __future__ import annotations

import functools
import re
import time
import unicodedata
from collections import Counter

MAX_RUN = 2                 # подряд от одного исполнителя
WINDOW = 12                 # окно последних дорожек
MAX_IN_WINDOW = 3           # 25 % от 12
EXPLORE_EVERY = 3           # каждая третья — исследование
REPEAT_SECONDS = 7 * 24 * 3600  # 1.6.5: правило недели — не повторять то, что играло за 7 суток
SINGLE_MAX_SECONDS = 12 * 60
FRESH_SECONDS = 7 * 24 * 3600
MIN_SECONDS = 120
MAX_SECONDS = 3 * 3600
ALBUM_SECONDS = 25 * 60     # дорожка длиннее — считаем альбомом (или «full album» в названии)
SHARE_LAST = 50             # music_taste: доля исполнителей за последние 50
SHARE_WARN = 0.30
RECENT_DAMP = 1.0           # 1.2.0: с весами — минус за каждое звучание в последних 12

ALBUM_RE = re.compile(r"full\s*album|\bfull\s*lp\b|полный\s+альбом|\(album\)|\[album\]", re.I)
ALBUM_WORD_RE = re.compile(r"(?<![^\W_])(?:album|альбом|lp)(?![^\W_])", re.I)   # отдельным словом

# 1.5.1: фильтр названий. Правило — фраза без учёта регистра, по границам слов; в конце слова
# допускается множественное число (mix → mixes). «...» — любой текст между частями, «#» — число,
# пробел, дефис и подчёркивание взаимозаменяемы (lo-fi = lofi = lo fi), «a + b» — обе части
# где угодно в названии.
TITLE_BLOCK_DEFAULT = [
    # безликие подборки
    "mix", "megamix", "playlist", "compilation", "best of ... mix",
    "motivational", "motivation", "inspirational", "uplifting + music", "uplifting + # hour",
    "# hour", "# hr", "hours of", "24/7", "lo-fi 24/7",
    "study music", "music for study", "music to study", "studying", "study + focus", "study + work",
    "focus music", "music for focus", "deep focus", "concentration music", "music for concentration",
    "work music", "music for work", "working music", "music for working", "coding music",
    "music for coding", "programming music", "music for programming",
    "relaxing music", "relaxing music for", "background music",
    # уроки, разборы, реакции
    "how to make", "how i made", "tutorial", "lesson", "reaction", "reacts to", "reacting to",
    "album review",
]
# 1.6.2: новые правила по версиям списка. Версия 1 — список 1.5.1 (выше). Модуль дописывает
# к списку хозяина в config.json только правила версий новее записанной в
# radio_title_block_version — каждое один раз, поэтому то, что хозяин удалил, не возвращается.
TITLE_BLOCK_ADDED = {
    2: [
        # уроки, разборы, студии и сэмплы
        "breakdown", "fl studio", "ableton", "logic pro", "reaper", "sample pack", "free sounds",
        "free samples", "preset", "vst", "how to", "how i", "how ... creates", "how ... makes",
        "how ... made", "how ... produces", "why", "making of", "behind the scenes", "production",
        "producer reacts", "cover", "course", "review", "interview", "podcast", "vlog",
        # переделки и «эффекты»
        "hopecore", "nightcore", "slowed", "reverb", "sped up", "8d", "bass boosted",
        # эфиры, петли, фон
        "lo-fi hip hop radio", "lo-fi girl", "live stream", "# hour loop", "# min loop",
        "# minute loop", "extended loop", "looped", "asmr", "meditation", "sleep music",
        "study with me",
        # подборки и рейтинги
        "top #", "ranking",
    ],
    # Другие видео, которые не являются треками.
    3: [
        "playthrough", "walkthrough", "gameplay", "let's play", "lets play", "longplay",
        "episode #", "vinyl shootout", "aoty", "unboxing", "first listen", "first time hearing",
    ],
}
TITLE_BLOCK_VERSION = max(TITLE_BLOCK_ADDED)
TITLE_BLOCK_DEFAULT = TITLE_BLOCK_DEFAULT + [r for v in sorted(TITLE_BLOCK_ADDED)
                                             for r in TITLE_BLOCK_ADDED[v] if r not in TITLE_BLOCK_DEFAULT]
TITLE_RULES_MAX = 200
TITLE_RULE_LEN = 100
EXPLORE_MAX_SECONDS = 100 * 60      # незнакомый исполнитель: дорожка до ~100 минут (или альбом)

# 1.6.3: жилы поиска
VEINS_PER_PICK = 5                  # жил за один подбор
VEIN_SEARCHES = 2                   # поисков на одну жилу
VEIN_EMPTY_SECONDS = 6 * 3600       # пустая жила не используется 6 часов
VEIN_FRESH_SECONDS = 24 * 3600      # (а): сначала любимые, которые не играли сутки
FALLBACK_SECONDS = REPEAT_SECONDS    # 1.6.5: запасной план — лайк, который не играл неделю (было 6 ч)
EXPAND_VEINS = 5                    # 1.6.5: расширение — ещё столько жил за подбор
EXPAND_GENERATIONS = 2              # и не больше двух кругов (второй — найденные в первом)
DISLIKE_SECONDS = 24 * 3600         # «не зашло» убирает исполнителя на сутки (если не «навсегда»)
DISCOVERED_MAX = 40                 # (в): столько найденных новых исполнителей помним
DISCOVERED_KEEP = 14 * 24 * 3600    # и не дольше двух недель
VEIN_ID_MAX = 80

# Метки в taste.json — по-русски; YouTube лучше ищет по-английски.
TAG_EN = {
    "эмбиент": "ambient", "амбиент": "ambient", "электроника": "electronic",
    "инструментал": "instrumental", "светлое": "uplifting", "ночь": "night", "ночное": "night",
    "джаз": "jazz", "постпанк": "post-punk", "пост-панк": "post-punk", "рок": "rock",
    "классика": "classical", "саундтрек": "soundtrack", "дождь": "rain", "спокойное": "calm",
    "под работу": "focus", "чилаут": "chillout", "даунтемпо": "downtempo", "синтвейв": "synthwave",
    "лоуфай": "lo-fi", "лоу-фай": "lo-fi", "пианино": "piano", "фортепиано": "piano",
    "гитара": "guitar", "нуар": "noir", "мелодичное": "melodic", "ритм": "beat",
    # 1.2.0: метки настроения для весов и подсказок контекста
    "тихое": "calm", "лёгкое": "light", "легкое": "light", "тёплое": "warm", "теплое": "warm",
    "бодрое": "upbeat", "без слов": "instrumental", "вокал": "vocal", "сон": "sleep",
    "джаз-хоп": "jazzhop", "медленное": "slow", "ретровейв": "synthwave",
}


def artist_key(name) -> str:
    """Ключ исполнителя: только буквы и цифры, без регистра. «Boa rds of Can ada» и
    «Boards of Canada» — один исполнитель."""
    return "".join(re.findall(r"[^\W_]+", str(name or "").casefold()))


def source_artist(title, artist) -> str:
    """Credit the supplied artist without attributing uploads to specific games or channels."""
    return str(artist) if artist is not None else ""


COMPILATION_WORD_RE = re.compile(
    r"(?<![^\W_])(?:ost|o\.s\.t\.?|soundtracks?|mix(?:es)?|megamix|playlists?|compilations?|ambience)"
    r"(?![^\W_])", re.I)
COMPILATION_MUSIC_RE = re.compile(r"(?<![^\W_])(?:music|musics|songs|sounds|beats|melod(?:y|ies)|tunes)"
                                  r"(?![^\W_])", re.I)
COMPILATION_MOOD_RE = re.compile(
    r"(?<![^\W_])(?:relax(?:ing|ation)?|chill(?:ed|out)?|calm(?:ing)?|peaceful|soothing|sleep(?:ing|y)?|"
    r"stud(?:y|ying)|focus|concentration|background|ambient|game|games|gaming|videogame|epic|"
    r"cinematic|fantasy|meditation|lo-?fi|healing|spa|work|working|coding|programming)(?![^\W_])", re.I)


def compilation_artist(name, extra=()) -> bool:
    """«Исполнитель» — на деле канал-подборка: по признакам выше или по списку хозяина extra
    (ключи artist_key, radio_compilation_channels в config.json)."""
    s = " ".join(str(name or "").split())
    if not s:
        return False
    if artist_key(s) in set(extra or ()):
        return True
    if COMPILATION_WORD_RE.search(s):
        return True
    return bool(COMPILATION_MUSIC_RE.search(s) and COMPILATION_MOOD_RE.search(s))


def taste_artist(title, artist, extra=()) -> str:
    """Ignore compilation channels when learning artist preferences."""
    a = source_artist(title, artist)
    return "" if compilation_artist(a, extra) else a


def is_album(title, duration) -> bool:
    try:
        long = float(duration) >= ALBUM_SECONDS
    except (TypeError, ValueError):
        long = False
    return long or bool(ALBUM_RE.search(str(title or "")))


def tag_words(tags) -> list[str]:
    out = []
    for t in tags or []:
        t = str(t).strip().casefold()
        w = TAG_EN.get(t) or (t if t.isascii() and re.fullmatch(r"[a-z0-9 &'-]{2,30}", t) else None)
        if w and w not in out:
            out.append(w)
    return out


def _rule_part(part: str) -> str:
    """Часть правила → регулярное выражение (синтаксис — над TITLE_BLOCK_DEFAULT)."""
    out = []
    i = 0
    while i < len(part):
        ch = part[i]
        if part.startswith("...", i):
            out.append(".*?")
            i += 3
            continue
        if ch == "#":
            out.append(r"\d+(?:[.,]\d+)?")
        elif ch in " -_":
            while i + 1 < len(part) and part[i + 1] in " -_":
                i += 1
            out.append(r"[\s\-_]*")
        else:
            out.append(re.escape(ch))
        i += 1
    rx = "".join(out)
    first, last = part[0], part[-1]
    if first.isalnum() or first == "#":
        rx = r"(?<![^\W_])" + rx
    # множественное число — только у слова длиннее буквы: «how i» не должно ловить «how is»
    if last.isalpha() and len(re.findall(r"[^\W_]+$", part)[0]) >= 2:
        rx += r"(?:e?s)?(?![^\W_])"
    elif last.isalpha():
        rx += r"(?![^\W_])"
    elif last.isalnum() or last == "#":
        rx += r"(?![^\W_])"
    return rx


class TitleFilter:
    """Безликие подборки, миксы, уроки и реакции — по названию (без учёта регистра).
    rules — список строк (из state/config.json); пустые и неправильные строки пропускаются,
    пустой список — фильтр выключен (так решил хозяин), None — правила по умолчанию."""

    def __init__(self, rules=None):
        rules = TITLE_BLOCK_DEFAULT if rules is None else rules
        self.rules: list[str] = []
        self._rx: list[tuple[str, list[re.Pattern]]] = []
        for r in (list(rules)[:TITLE_RULES_MAX] if isinstance(rules, (list, tuple)) else []):
            if not isinstance(r, str):
                continue
            r = " ".join(r.casefold().split())[:TITLE_RULE_LEN]
            parts = [p.strip() for p in r.split(" + ")]
            # часть из одних «...» и «#» совпала бы с чем угодно — такое правило не берём
            if not r or r in self.rules or not all(p.replace("...", "").strip(" #-_") for p in parts):
                continue
            try:
                self._rx.append((r, [re.compile(_rule_part(p), re.I) for p in parts]))
            except re.error:
                continue
            self.rules.append(r)

    def match(self, title, soft: bool = False, *, catalogued: bool = False) -> str | None:
        """Первое сработавшее правило или None (название чистое). 1.7.0: soft — альбом, OST или
        дорожка любимого исполнителя или метки: тогда «мягкие» правила (SOFT_RULES: why, cover,
        reverb, course, production, review) срабатывают только вместе с явным маркером урока
        (LESSON_RE: how, tutorial, reaction, breakdown…) — «Why Worry», «Reverb Dreams (Full
        Album)» проходят. Для безвестных «исследований» (soft=False) — строго, как раньше."""
        t = str(title or "").casefold()
        lesson = None
        for r, parts in self._rx:
            name = re.sub(r"\(\s*original\s+mix\s*\)", " ", t) if catalogued and r == "mix" else t
            if all(p.search(name) for p in parts):
                if soft and r in SOFT_RULES:
                    if lesson is None:
                        lesson = bool(LESSON_RE.search(t))
                    if not lesson:
                        continue
                return r
        return None


# 1.7.0: правила, которые ловят и настоящие песни со словом в названии, и маркеры урока, без
# которых эти правила у альбомов, любимых и меток не срабатывают
SOFT_RULES = frozenset({"why", "cover", "reverb", "course", "production", "review"})
LESSON_RE = re.compile(
    r"(?<![^\W_])(?:how|tutorials?|lessons?|reactions?|reacts?|reacting|breakdowns?|explained|"
    r"explain(?:ing|s)?|analysis|analy[sz]ing|analy[sz]ed|theory|masterclass|guide|walkthrough|"
    r"making\s+of|fl\s*studio|ableton|logic\s*pro|interview|podcast|vlog|step\s+by\s+step)(?![^\W_])",
    re.I)
SOFT_ALBUM_RE = re.compile(r"(?<![^\W_])(?:album|альбом|lp|ost|o\.s\.t|soundtracks?|score)(?![^\W_])", re.I)


def soft_title(title) -> bool:
    """1.7.0: название альбома или саундтрека («album», «OST», «soundtrack», «LP»)."""
    t = str(title or "")
    return bool(ALBUM_RE.search(t) or SOFT_ALBUM_RE.search(t))


def album_title(title) -> bool:
    """В названии прямо сказано, что это альбом («Full Album», «album», «LP»)."""
    t = str(title or "")
    return bool(ALBUM_RE.search(t) or ALBUM_WORD_RE.search(t))


# 1.6.2: «похоже на музыку». Название «Исполнитель — Название» (дефис, короткое или длинное
# тире между пробелами), слева — короткое имя, справа — хоть одна буква или цифра.
TITLE_SEP_RE = re.compile(r"\s+[-\u2010-\u2015]\s+")
TITLE_ARTIST_MAX = 60
TITLE_ARTIST_WORDS = 8
CHANNEL_TOPIC_RE = re.compile(r"\s*-\s*topic\s*$", re.I)
CHANNEL_OFFICIAL_RE = re.compile(r"(?:\s*vevo|\s*[(\[]?\s*official(?:\s+(?:artist\s+)?channel)?\s*[)\]]?)\s*$",
                                 re.I)
BEST_OF_RE = re.compile(r"^\W*(?:the\s+)?(?:very\s+)?best\s+of\s+(.+)$", re.I)


def title_artist(title) -> str:
    """Имя слева в названии «Исполнитель — Название» или пусто, если название не такого вида."""
    parts = TITLE_SEP_RE.split(str(title or "").strip(), maxsplit=1)
    if len(parts) != 2:
        return ""
    left, right = parts[0].strip(), parts[1]
    if not (0 < len(left) <= TITLE_ARTIST_MAX and len(left.split()) <= TITLE_ARTIST_WORDS):
        return ""
    if not artist_key(left) or not artist_key(right):
        return ""
    return left


def channel_info(channel) -> tuple[str, str]:
    """Канал → (ключ имени без «- Topic», «VEVO», «Official», вид: topic | official | plain).
    Пустой канал — ("", "")."""
    ch = " ".join(str(channel or "").split())
    if not ch:
        return "", ""
    if CHANNEL_TOPIC_RE.search(ch):
        return artist_key(CHANNEL_TOPIC_RE.sub("", ch)), "topic"
    if CHANNEL_OFFICIAL_RE.search(ch):
        name = CHANNEL_OFFICIAL_RE.sub("", ch)
        if artist_key(name):
            return artist_key(name), "official"
    return artist_key(ch), "plain"


def music_like(c: dict, liked_key: str | None = None) -> str | None:
    """Почему кандидат похож на музыку (коротко) или None. c — запись выдачи: title, channel
    (может не быть), categories (может не быть), artist_meta (исполнитель из метаданных, может не
    быть). liked_key — ключ любимого исполнителя, если ищем его дорожку: тогда название и канал
    должны быть его, и разрешено «Best of <исполнитель>». Канал неизвестен — остаётся только
    название (и категория), то есть такой кандидат проходит труднее."""
    cats = c.get("categories")
    if isinstance(cats, (list, tuple)) and any(str(x).strip().casefold() == "music" for x in cats):
        return "категория Music"
    title = str(c.get("title") or "")
    left = title_artist(title)
    if left and (not liked_key or liked_key in artist_key(left)):
        return "название «исполнитель — название»"
    ck, kind = channel_info(c.get("channel"))
    if ck:
        if kind == "topic" and (not liked_key or ck == liked_key):
            return "канал Topic"
        if kind == "official" and (not liked_key or ck == liked_key):
            return "официальный канал"
        expect = liked_key or artist_key(c.get("artist_meta"))
        if expect and ck == expect:
            return "канал исполнителя"
    if liked_key:
        m = BEST_OF_RE.match(title)
        if m and artist_key(m.group(1)).startswith(liked_key):
            return "best of любимого"
    return None


CYRILLIC_TO_LATIN = str.maketrans(dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщыэюя",
    "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch y e yu ya".split(),
    strict=True,
)) | {"ь": "", "ъ": ""})


@functools.lru_cache(maxsize=4096)
def rotation_key(key: str) -> str:
    """Свести распространённые различия написания для подсчёта исполнителей."""
    latin = unicodedata.normalize("NFKD", key.translate(CYRILLIC_TO_LATIN))
    return "".join(char for char in latin if char.isalnum()).replace("ct", "kt")


def allowed(key: str, seq: list[str], *, avoid_cycle: bool = False) -> bool:
    """Можно ли поставить исполнителя key следующим после последовательности seq."""
    if not key:
        return True             # исполнитель неизвестен — правила к нему не применить
    if avoid_cycle:
        key = rotation_key(key)
        seq = [rotation_key(k) for k in seq[-WINDOW:]]
        if len(seq) >= 3 and seq[-3] and seq[-3] == seq[-1] and seq[-2] == key != seq[-1]:
            return False
    run = 0
    for k in reversed(seq):
        if k != key:
            break
        run += 1
    if run >= MAX_RUN:
        return False
    return seq[-(WINDOW - 1):].count(key) + 1 <= MAX_IN_WINDOW


def signal_time(x: dict) -> float | None:
    """Когда поставлен лайк или «не зашло»: поле t, а у старых записей — дата (полдень)."""
    try:
        t = float(x["t"])
        if t == t and abs(t) != float("inf"):
            return t
    except (KeyError, TypeError, ValueError):
        pass
    try:
        return time.mktime(time.strptime(str(x.get("date"))[:10] + " 12", "%Y-%m-%d %H"))
    except (ValueError, OverflowError):
        return None


def duration_ok(d) -> bool:
    try:
        d = float(d)
    except (TypeError, ValueError):
        return False            # нет длительности — прямой эфир или непонятное
    return MIN_SECONDS <= d <= MAX_SECONDS


NON_TRACK_RE = re.compile(r"\b(?:full\s+(?:album|ep|soundtrack|discography)|discography|compilation|"
                          r"full\s+performance|\d+(?:th|st|nd|rd)\s+anniversary\s+concert|"
                          r"music\s*(?:&|and)\s*ambience|"
                          r"(?:gameplay|walkthrough|playthrough|tutorial|guide)(?=\s*[|:!]|\s*$)|"
                          r"unlock\s+in.game|полный\s+альбом|гайд\s+по|karaoke\s+version|"
                          r"music\s+collections?\s*#\s*\d+)\b|\(\s*(?:karaoke|караоке)\s*\)", re.I)
TRAILER_RE = re.compile(r"\b(?:official(?:\s+(?:steam|launch|gameplay|game))*|steam|launch|gameplay|main)"
                        r"\s+trailer(?=\b|ㅣ)", re.I)
GAME_PROMO_RE = re.compile(r"\b(?:review|game\s+overview|landscape\s+mode|"
                           r"is\s+it\s+worth\s+(?:it\s+)?(?:playing\s+)?in\s+20\d\d)\b", re.I)


def non_music_video(title) -> bool:
    title = str(title or "")
    return bool(TRAILER_RE.search(title) or GAME_PROMO_RE.search(title))


def single_title(title) -> bool:
    return not (ALBUM_RE.search(str(title or "")) or NON_TRACK_RE.search(str(title or ""))
                or non_music_video(title))


def single_track(title, duration) -> bool:
    return duration_ok(duration) and float(duration) <= SINGLE_MAX_SECONDS and single_title(title)


def artist_matches(c: dict, key: str) -> bool:
    """Сопоставить исполнителя целиком. Имя загрузчика — только подсказка."""
    title = c.get("title")
    meta = artist_key(c.get("artist_meta"))
    channel, kind = channel_info(c.get("channel"))
    if meta:
        return meta == key
    if kind in ("topic", "official"):
        return channel == key
    left = title_artist(title)
    match = BEST_OF_RE.match(str(title or ""))
    return key == artist_key(left or (match.group(1) if match else c.get("artist")))


EDITION_RE = re.compile(r"(?<![^\W_])(?:full\s*(?:album|lp)|полный\s+альбом|deluxe(?:\s*(?:version|edition))?"
                        r"|expanded\s*edition|remaster(?:ed)?(?:\s*version)?"
                        r"|official(?:\s*(?:music\s*video|lyric\s*video|video|audio|visuali[sz]er))?"
                        r"|lyrics?\s*video|music\s*video|visuali[sz]er|(?:hd|hq|4k)\s*(?:audio|video)?"
                        r"|album\s*version|(?:19|20)\d\d)(?![^\W_])", re.I)
BRACKETS_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}|【[^【】]*】|「[^「」]*」")


@functools.lru_cache(maxsize=16384)
def _track_key(title, artist) -> str:
    """Ключ «исполнитель название» для сравнения без id (с id сравнение идёт по id): без
    регистра и пунктуации, без скобок с содержимым — (Official Audio), [HD], (Full Album), (2014) —
    и без пометок вроде Full Album, Deluxe Version, Official, без годов. Если после чистки от
    названия ничего не осталось («(Untitled)», «1999»), берётся название как есть — иначе ключ стал
    бы одним исполнителем и совпал бы с любой его дорожкой без названия."""
    title = str(title or "")
    a = str(artist or "")
    artist_words = re.findall(r"[^\W_]+", a.casefold())
    left = title_artist(title)
    artist_prefix = bool(a and left and artist_key(left) == artist_key(a))
    if artist_prefix:
        title = TITLE_SEP_RE.split(title, maxsplit=1)[1]
    t = title.casefold()
    while True:                               # вложенные скобки: «(Live (2014))»
        t2 = BRACKETS_RE.sub(" ", t)
        if t2 == t:
            break
        t = t2
    words = re.findall(r"[^\W_]+", EDITION_RE.sub(" ", t))
    if not words:
        words = re.findall(r"[^\W_]+", title.casefold())
    n = len(artist_words)
    if not artist_prefix and n and len(words) > n and words[:n] == artist_words:
        words = words[n:]
    return " ".join(artist_words + words)


class Context:
    """Всё, что нужно для одного подбора. history — список {t, id, title, artist, source, album}
    по времени; queue — записи очереди (их исполнители уже «впереди»)."""

    def __init__(self, taste: dict, history: list, queue: list, now: float,
                 radio_n: int = 0, triple_liked: list | None = None, current: dict | None = None,
                 prefs=None, titles: TitleFilter | None = None,
                 explore_max_seconds: float = EXPLORE_MAX_SECONDS, log=None,
                 dislike_seconds: float | None = None, compilation_keys=(), singles: bool = False,
                 avoid_artist_cycles: bool = False):
        self.now = now
        # 1.7.0: каналы-подборки, помеченные хозяином (ключи artist_key); признаки — compilation_artist
        self.compilation_keys = frozenset(compilation_keys or ())
        self.singles = singles
        self.avoid_artist_cycles = avoid_artist_cycles
        self.current = current if isinstance(current, dict) else None
        # 1.6.2: log(id, строка) — одна короткая строка на каждого отброшенного фильтром (log.txt)
        self.log = log
        # 1.5.1: фильтр названий (None — правила по умолчанию) и предел длины у незнакомых
        self.titles = titles if titles is not None else TitleFilter()
        self.explore_max = float(explore_max_seconds)
        # что отброшено и почему ({"title": n, "long": n}) и примеры — для честной причины
        self.rejected: Counter = Counter()
        self.rejected_examples: list[str] = []
        self._rejected_ids: set[str] = set()
        # prefs (prefs.Prefs, с 1.2.0) — веса вкуса и контекст. Они только меняют порядок
        # кандидатов; правила разнообразия ниже от них не зависят. Без prefs — как в 1.1.0.
        self.prefs = prefs
        self.radio_n = int(radio_n or 0)
        # любимые, уже взятые в этой тройке (в начале тройки список пуст)
        self.triple_liked = [k for k in (triple_liked or []) if k] if self.radio_n % EXPLORE_EVERY else []
        likes = [x for x in taste.get("likes") or [] if isinstance(x, dict)]
        dislikes = [x for x in taste.get("dislikes") or [] if isinstance(x, dict)]
        self.dislikes = dislikes
        # «не зашло» на исполнителя: dislike_seconds=None — навсегда (как до 1.6.3), иначе —
        # пока не прошло столько с последнего «не зашло» на него. Запись без времени — действует.
        self.dislike_seconds = dislike_seconds
        last_dis: dict[str, float | None] = {}
        for x in dislikes:
            k = artist_key(x.get("artist"))
            if not k:
                continue
            ts = signal_time(x)
            prev = last_dis.get(k, 0.0)
            last_dis[k] = None if ts is None or prev is None else max(prev, ts)
        # 1.8.0: у исполнителя с лайками хозяина «не зашло» убирает только
        # саму дорожку (disliked_track), исполнитель остаётся в подборе; незнакомого — как раньше
        self.liked_keys = {artist_key(x.get("artist")) for x in likes} - {""}
        self.disliked_artists = {k for k, ts in last_dis.items() if k not in self.liked_keys and
                                 (dislike_seconds is None or ts is None or now - ts < dislike_seconds)}
        self.dislike_until = {k: (None if dislike_seconds is None or ts is None else ts + dislike_seconds)
                              for k, ts in last_dis.items() if k in self.disliked_artists}
        if singles:
            self.disliked_artists = {artist_key(x.get("artist")) for x in dislikes
                                     if x.get("scope") == "artist"} - {""}
            self.dislike_until = dict.fromkeys(self.disliked_artists)
        self.taste_artists = ({artist_key(x.get("artist")) for x in likes} | set(last_dis)) - {""}
        self.likes = likes
        # любимые исполнители: из лайков (1.8.0: и с «не зашло» на отдельные дорожки); новые лайки — главнее
        liked: dict[str, dict] = {}
        for x in likes:
            k = artist_key(x.get("artist"))
            if not k or k in self.disliked_artists or self.is_compilation(x.get("artist")):
                continue                    # 1.7.0: канал-подборка — не любимый исполнитель
            a = liked.setdefault(k, {"key": k, "name": "", "tags": Counter(), "n": 0})
            a["name"] = str(x.get("artist")).strip()[:100]
            a["n"] += 1
            for t in tag_words(x.get("tags")):
                a["tags"][t] += 1
        self.liked = liked
        # любимые, у которых есть «не зашло» на отдельные дорожки: они в подборе (1.6.3 — по сроку,
        # с 1.8.0 — всегда), а сами эти дорожки — нет
        self.returned = [liked[k]["name"] for k in sorted(last_dis) if k in liked]
        self.history = sorted((h for h in history or [] if isinstance(h, dict)),
                              key=lambda h: float(h.get("t") or 0))
        self.last_played: dict[str, float] = {}
        for h in self.history:
            k = artist_key(h.get("artist"))
            if k:
                self.last_played[k] = float(h.get("t") or 0)
        self.queue = [e for e in queue or [] if isinstance(e, dict)]
        self.queued_artists = Counter(artist_key(e.get("artist")) for e in self.queue)
        self.recent_seconds: Counter = Counter()
        last_plays = self.history[-WINDOW:]
        for i, h in enumerate(last_plays):
            end = _num(last_plays[i + 1].get("t")) if i + 1 < len(last_plays) else now
            seconds = min(_num(h.get("duration")), max(0, end - _num(h.get("t"))))
            self.recent_seconds[artist_key(h.get("artist"))] += seconds
        # реальная последовательность: история, текущая (если её почему-то нет в истории —
        # туда она пишется при старте), очередь по порядку
        cur = [current] if isinstance(current, dict) and not _in_history(current, self.history) else []
        self.seq = [artist_key(h.get("artist")) for h in self.history + cur] + \
                   [artist_key(e.get("artist")) for e in self.queue]
        # Count actual radio plays and the order already queued, never manual playlists.
        recent = [h for h in last_plays if not h.get("t") or 0 <= now - _num(h["t"]) < 3 * 3600]
        self.recent_radio = [e for e in recent + cur + self.queue
                             if e.get("radio") or e.get("kind") in ("liked", "explore")
                             or e.get("source") == "radio"][-6:]
        self.recent_veins = Counter(k for e in self.recent_radio for k in self.vein_keys(e))
        self.tired = self._skip_pressure(taste, now)
        # Просьба сменить направление действует только на ближайший час.
        change = taste.get("rotation_break")
        if isinstance(change, dict) and 0 <= (age := now - _num(change.get("t"))) < 3600:
            for key in self.vein_keys(change):
                self.tired[key] = max(self.tired.get(key, 0), 8 * (1 - age / 3600))
        # A familiar seed can recur every seventh track without appearing twice
        # in the short window. Use the evening as a softer tie breaker, radio only.
        self.session_veins = Counter()
        for play in reversed(self.history):
            age = now - _num(play.get("t"))
            if age > 3 * 3600:
                break
            if age >= 0 and (play.get("source") == "radio" or play.get("kind") in ("liked", "explore")):
                self.session_veins.update(self.vein_keys(play))
        # Слабая поправка за повторение источника в разные дни. Учитывается
        # только радио, без веса от одного длинного альбома или ручной очереди.
        days = {}
        for play in self.history[-1200:]:
            age = now - _num(play.get("t"))
            if not 3 * 3600 <= age < 7 * 86400 or play.get("source") != "radio":
                continue
            for source in self.vein_keys(play):
                days.setdefault(source, set()).add(int(age // 86400))
        self.weekly_veins = {key: len(buckets) for key, buckets in days.items()}
        self.recent_ids, self.recent_keys = self.played_sets()
        # после альбома, включённого целиком (не радио), — другой исполнитель
        self.blocked: set[str] = set()
        if self.history and not self.queue:
            last = self.history[-1]
            if last.get("source") != "radio" and (last.get("album") or
                                                  is_album(last.get("title"), last.get("duration"))):
                k = artist_key(last.get("artist"))
                if k:
                    self.blocked.add(k)
        self.tried: set[str] = set()
        # 1.6.3: жилы — что нашлось за этот подбор (снаружи пишется в radio_veins.json)
        self.discovered: dict[str, dict] = {}
        self.vein_report: list[dict] = []
        self.last_query: str | None = None
        self._seen_q: set[str] = set()      # запросы этого подбора (основные жилы и расширение)
        # 1.6.5: для music_status — сколько кандидатов прошли все правила (новых) и сколько
        # отброшено правилом недели (игравшее за 7 суток, текущая и очередь)
        self.fresh_ids: set[str] = set()
        self.repeat_ids: set[str] = set()

    def is_compilation(self, name) -> bool:
        """1.7.0: «исполнитель» — канал-подборка: жилы по нему не открываются."""
        return compilation_artist(name, self.compilation_keys)

    # ------------------------------------------------------------ кто может быть следующим
    @staticmethod
    def vein_keys(entry: dict) -> set[str]:
        """One musical source can arrive through multiple providers and different artists."""
        keys = set()
        for value in (entry.get("seed_artist"), entry.get("artist_key"), entry.get("artist"), entry.get("key")):
            if isinstance(value, str) and (key := rotation_key(artist_key(value))):
                keys.add("artist:" + key)
        vein = entry.get("vein")
        if isinstance(vein, str):
            kind, _, key = vein.partition(":")
            if kind in ("artist", "tracks", "albums", "new") and key:
                keys.add("artist:" + rotation_key(key.split(":")[0]))
            elif kind == "tag":
                keys.add(vein.casefold())
        pool = entry.get("catalog_pool")
        if isinstance(pool, str) and pool:
            keys.add("pool:" + pool)
        return keys

    @classmethod
    def _skip_pressure(cls, taste: dict, now: float) -> dict[str, float]:
        """Два разных трека одной ветки пропущены в начале. Дадим ей отдохнуть
        на час без новых дизлайков. Дослушивание или лайк снимают этот сигнал."""
        events = []
        for field in ("events", "likes"):
            rows = taste.get(field) or []
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                age = now - _num(row.get("t"))
                if 0 <= age < 3600 and (field == "likes" or row.get("source") == "radio"):
                    events.append((age, row, field == "likes"))
        skips = {}
        for age, row, liked in sorted(events, key=lambda e: -e[0]):
            keys = cls.vein_keys(row)
            if liked or row.get("kind") in ("finish", "like"):
                for key in keys:
                    skips.pop(key, None)
                continue
            if row.get("kind") != "skip" or row.get("how") != "next":
                continue
            part = row.get("listened_fraction")
            if type(part) not in (int, float) or not 0 <= part <= 0.25:
                continue
            track = (_track_key(str(row["title"]), str(row.get("artist") or ""))
                     if row.get("title") else row.get("id"))
            if isinstance(track, str) and track:
                for key in keys:
                    skips.setdefault(key, {})[track] = age
        return {k: 1.5 * (1 - sorted(rows.values())[1] / 3600)
                for k, rows in skips.items() if len(rows) >= 2}

    def vein_pressure(self, candidate: dict) -> float:
        """Prefer a different source without rejecting an otherwise playable candidate."""
        keys = self.vein_keys(candidate)
        recent = max((self.recent_veins[k] for k in keys), default=0)
        session = max((self.session_veins[k] for k in keys), default=0)
        fatigue = max((self.tired.get(k, 0) for k in keys), default=0)
        days = max((self.weekly_veins.get(k, 0) for k in keys), default=0)
        return (max(0, recent - 1) + 0.25 * min(3, max(0, session - 3)) + fatigue
                + 0.1 * max(0, days - 2))

    def explain(self, entry):
        reasons = []
        if self.prefs is not None:
            score = self.prefs.radio_feedback(entry)
            if score > 0.5:
                reasons.append("есть положительные реакции на запись или похожую музыку")
            tags = set(entry.get("feature_tags") or []) | set(entry.get("tags") or [])
            if tags & set(self.prefs.prefer):
                reasons.append("совпадает с текущими музыкальными предпочтениями")
        if self.recent_radio and not self.vein_pressure(entry) and not any(
                self.vein_keys(entry) & self.vein_keys(old) for old in self.recent_radio[-3:]):
            reasons.append("смена направления после недавних треков")
        if not reasons and entry.get("kind") == "explore":
            reasons.append("пробую новое звучание")
        return " · ".join(reasons[:2])

    def rotate_phases(self, phases: list[str]) -> list[str]:
        # Keep the ready reserve, one-off exploration and offline recovery in their own slots.
        if len(self.recent_radio) < 3:
            return phases
        # Меняем приоритет источника и при чередовании разных веток одного каталога.
        if len(self.recent_radio) >= 5 and self.radio_n % 5 == 4:
            providers = {"listenbrainz": "catalog", "tracks": "artist"}
            recent = (str(e.get("vein") or "").split(":")[0] for e in self.recent_radio[-5:])
            pools = Counter(providers.get(p, p) for p in recent)
            pools.pop("", None)
            if pools:
                aliases = {"catalog_reserve": "catalog", "artist_more": "artist", "familiar_library": "library",
                           "discography_more": "discography"}
                movable = [p for p in phases if p not in ("fallback", "starter", "courage")]
                ordered = iter(sorted(movable, key=lambda p: pools[aliases.get(p, p)]))
                phases = [next(ordered) if p in movable else p for p in phases]
        streak = {e.get("vein") for e in self.recent_radio[-3:]}
        if len(streak) != 1:
            return phases
        key = str(streak.pop() or "").split(":")[0]
        # Catalog entries carry the provider name, while the scheduler uses phase names.
        # Keep ListenBrainz Labs ("labs") separate from the ordinary catalog.
        if key == "listenbrainz":
            key = "catalog"
        elif key == "tracks":
            key = "artist"
        sources = {"library": ("library", "familiar_library"), "artist": ("artist", "artist_more"),
                   "discography": ("discography", "discography_more"),
                   "catalog": ("catalog", "catalog_reserve")}.get(key, (key,))
        return sorted(phases, key=lambda phase: phase in sources)

    def slot_kind(self) -> str:
        return "explore" if self.radio_n % EXPLORE_EVERY == EXPLORE_EVERY - 1 else "liked"

    def can_play(self, key: str) -> bool:
        return (key not in self.blocked and
                (not self.avoid_artist_cycles or rotation_key(key) not in self.blocked) and
                allowed(key, self.seq, avoid_cycle=self.avoid_artist_cycles))

    def recently_played(self, entry: dict) -> bool:
        return ((bool(entry.get("id")) and str(entry["id"]) in self.recent_ids)
                or bool(_entry_keys(entry) & self.recent_keys))

    def rank(self, entry: dict) -> tuple:
        key = entry["artist_key"]
        in_queue = self.queued_artists[key]
        days = min(7, max(0, self.now - self.last_played.get(key, 0)) / 86400)
        preferred = entry.get("kind") == self.slot_kind()
        repetition = self.seq[-WINDOW:].count(key) + min(3, self.recent_seconds[key] / 600)
        if self.singles and self.prefs is not None:
            score = self.prefs.radio_score(entry) + 0.25 * days + 2 * preferred - repetition - 2 * in_queue
            return (-score, in_queue, self.last_played.get(key, 0),
                    _track_key(entry.get("title"), entry.get("artist")))
        tags = entry.get("tags") or []
        taste = (self.prefs.artist(key) + self.prefs.track(entry) + 0.35 * sum(self.prefs.tag(t) for t in tags[:3])
                 if self.prefs else 0)
        return (in_queue, -(taste + 0.5 * days + 2 * preferred - repetition),
                self.last_played.get(key, 0), _track_key(entry.get("title"), entry.get("artist")))

    def played_within(self, key: str, seconds: float) -> bool:
        t = self.last_played.get(key)
        return t is not None and self.now - t < seconds

    def liked_order(self) -> list[dict]:
        """Любимые по весам вкуса и давности звучания."""
        base = sorted(self.liked.values(),
                      key=lambda a: (self.last_played.get(a["key"], 0.0), -a["n"], a["key"]))
        if self.prefs is None:
            return base
        if self.singles:
            return sorted(base, key=lambda a: self.rank({"artist": a["name"], "artist_key": a["key"],
                                                        "kind": "liked"}))
        # по весу (с учётом контекста) минус RECENT_DAMP за каждое его звучание в последних 12 —
        # чтобы два самых тяжёлых не забирали все «любимые» места; при равенстве — прежний порядок
        recent = self.seq[-WINDOW:]
        return sorted(base, key=lambda a: -round(self.prefs.artist(a["key"])
                                                 - RECENT_DAMP * recent.count(a["key"]), 3))

    def all_tags(self) -> list[str]:
        c = Counter()
        for a in self.liked.values():
            c.update(a["tags"])
        base = [t for t, _ in c.most_common()]
        return base if self.prefs is None else self.prefs.explore_tags(base)

    # ------------------------------------------------------------ запросы
    def _liked_queries(self, a: dict, kind: str) -> list[dict]:
        tags = [t for t, _ in a["tags"].most_common()]
        qs = []
        if tags:
            if self.prefs is None:
                t = tags[(self.radio_n // EXPLORE_EVERY) % len(tags)]
            else:                       # подходящая к контексту метка — первой (из двух лучших)
                tags = self.prefs.order_tags(tags)
                t = tags[(self.radio_n // EXPLORE_EVERY) % min(2, len(tags))]
            qs.append((f"{a['name']} {t}", [t]))
        # 1.5.1: не «mix» — подборки фильтр названий всё равно отбросит; ищем альбомы и дорожки
        qs.append((f"{a['name']} {'official audio' if self.singles else 'album'}", []))
        return [{"kind": kind, "artist": a["name"], "key": a["key"], "query": q, "tags": tg}
                for q, tg in qs]

    def queries(self) -> list[dict]:
        """Запросы по порядку предпочтения. Сначала — нужный по счёту вид (2 любимых : 1
        исследование); если для него никого нельзя (правила разнообразия), — другой вид, чтобы
        музыка не оборвалась, но правила разнообразия не нарушаются никогда."""
        liked_q = []
        for a in self.liked_order():
            if not self.can_play(a["key"]) or a["key"] in self.triple_liked:
                continue
            liked_q += self._liked_queries(a, "liked")
        explore_q = []
        tags = self.all_tags()
        names = [a["name"] for a in self.liked_order()]
        if tags or names:
            r = self.radio_n // EXPLORE_EVERY
            # с весами — вращаем только лучшие метки (подходящие к контексту)
            span = len(tags) if self.prefs is None else min(3, len(tags))
            variants = []
            if len(tags) >= 2:
                i = r % span
                pair = [tags[i], tags[(i + 1) % len(tags)]]
                variants.append((f"{pair[0]} {pair[1]} music", pair))
            elif tags:
                variants.append((f"{tags[0]} music", [tags[0]]))
            if names:
                variants.append((f"artists like {names[r % len(names)]}", []))
            if tags and names:
                t = tags[r % span]
                variants.append((f"{t} music like {names[(r + 1) % len(names)]}", [t]))
            k = r % len(variants)
            for q, tg in variants[k:] + variants[:k]:
                explore_q.append({"kind": "explore", "artist": None, "key": None, "query": q, "tags": tg})
        for a in self.liked_order():   # любимый, который не играл неделю, — тоже исследование
            if self.can_play(a["key"]) and not self.played_within(a["key"], FRESH_SECONDS):
                explore_q += self._liked_queries(a, "explore")[:1]
        if self.slot_kind() == "explore":
            return explore_q + liked_q
        return liked_q + explore_q

    # ------------------------------------------------------------ кандидаты из выдачи
    def disliked_track(self, c: dict) -> bool:
        """«Не зашло»: сама дорожка (id или нормализованное название) — навсегда; исполнитель —
        по сроку."""
        artist = source_artist(c.get("title"), c.get("artist"))
        if artist_key(artist) in self.disliked_artists:
            return True
        ck = _track_key(c.get("title"), c.get("artist"))
        ck2 = _track_key(c.get("title"), artist)
        keys = _entry_keys(c) | {ck, ck2} - {""}
        for d in self.dislikes:
            if d.get("id") and c.get("id") and d["id"] == c["id"]:
                return True
            if keys & _entry_keys(d):
                return True
        return False

    @staticmethod
    def soft_for(q: dict | None, c: dict) -> bool:
        """1.7.0: мягкий фильтр названий — альбом или OST, любимый исполнитель (q["key"]) или
        жила по любимому, его альбомам или метке (q["soft"])."""
        return bool(q and (q.get("key") or q.get("soft"))) or soft_title(c.get("title"))

    def filter(self, q: dict, results: list) -> list[dict]:
        out = []
        for c in results or []:
            if not isinstance(c, dict) or not c.get("id"):
                continue
            cid = str(c["id"])
            if cid in self.tried:
                continue
            if self.recently_played(c):
                self.repeat_ids.add(cid)
                continue
            if not duration_ok(c.get("duration")):
                continue
            # безликая подборка, урок, реакция — у всех; 1.7.0: у альбома, OST, любимого и метки
            # «мягкие» правила — только вместе с маркером урока
            rule = self.titles.match(c.get("title"), soft=self.soft_for(q, c))
            if rule:
                self._reject("title", c, rule)
                continue
            if self.singles and not single_track(c.get("title"), c.get("duration")):
                self._reject("title", c, "формат отдельного трека")
                continue
            if self.disliked_track(c):
                continue
            ck = artist_key(c.get("artist"))
            if q["key"]:                    # любимый исполнитель: дорожка должна быть его
                if not artist_matches(c, q["key"]):
                    self._reject("nomusic", c, None, q)
                    continue
                artist, key = q["artist"], q["key"]
            else:                           # исследование: исполнитель, которого нет в taste.json
                if not ck or ck in self.taste_artists:
                    continue
                artist, key = str(c.get("artist")), ck
            # 1.6.2: похоже ли на музыку (у любимого — его название или канал, «Best of» можно)
            if not music_like(c, q["key"]):
                self._reject("nomusic", c, None, q)
                continue
            if key not in self.liked and float(c["duration"]) > self.explore_max \
                    and not album_title(c.get("title")):
                self._reject("long", c, None)   # незнакомый: длинное без «album» — не берём
                continue
            # тот же ключ, что потом проверит check_queue (с исполнителем, как его записал подбор):
            # иначе взятое сразу выбрасывалось бы из запаса
            if self.recently_played({**c, "artist": artist}):
                self.repeat_ids.add(cid)
                continue
            if self.disliked_track({**c, "artist": artist}):
                continue
            if not self.can_play(key):
                continue
            self.fresh_ids.add(cid)
            out.append({**c, "artist": artist, "artist_key": key, "kind": q["kind"], "query": q["query"],
                        "tags": list(q.get("tags") or [])})
        if self.singles:
            out.sort(key=self.rank)
        elif not q["key"]:                  # сначала те, кого неделю не было
            if self.prefs is None:
                out.sort(key=lambda c: self.played_within(c["artist_key"], FRESH_SECONDS))
            else:                           # …а среди них — без пропусков и дизлайков меток
                out.sort(key=lambda c: (self.played_within(c["artist_key"], FRESH_SECONDS),
                                        -round(self.prefs.artist(c["artist_key"]), 3)))
        return out

    def reject_reason(self, why: str, rule: str | None, q: dict | None = None) -> str:
        """Причина отказа одной короткой фразой — для журнала."""
        if why == "title":
            return f"правило «{rule}» (radio_title_block)"
        if why == "long":
            return f"длиннее {int(self.explore_max // 60)} мин без «album» у нового исполнителя"
        who = "любимого" if q and q.get("key") else "нового исполнителя"
        return (f"не похоже на музыку ({who}: нет «Исполнитель — Название», канала Topic, "
                f"официального или с именем исполнителя, категории Music)")

    def _reject(self, why: str, c: dict, rule: str | None, q: dict | None = None) -> None:
        cid = str(c.get("id"))
        if cid in self._rejected_ids:
            return                          # одна дорожка в двух выдачах — считается один раз
        self._rejected_ids.add(cid)
        self.rejected[why] += 1
        if len(self.rejected_examples) < 2:            # причина в состоянии — до 240 знаков
            ex = f"«{str(c.get('title') or '')[:50]}»"
            tag = rule if rule else ("длинная" if why == "long" else "не музыка")
            self.rejected_examples.append(f"{ex} ({tag})")
        if self.log is not None:
            try:
                self.log(cid, f"«{str(c.get('title') or '')[:80]}» [{cid}] — "
                              f"{self.reject_reason(why, rule, q)}")
            except Exception:  # noqa: BLE001 — журнал не должен ронять подбор
                pass

    def rejected_text(self) -> str:
        """Что отбросили фильтр названий, предел длины и проверка «похоже на музыку» — для
        причины в music_status. Пусто — ничего не отбрасывали."""
        n_t, n_l, n_m = self.rejected["title"], self.rejected["long"], self.rejected["nomusic"]
        if not (n_t or n_l or n_m):
            return ""
        parts = []
        if n_t:
            parts.append(f"по названию (безликие подборки, уроки) — {n_t}")
        if n_m:
            parts.append(f"не похожи на музыку — {n_m}")
        if n_l:
            parts.append(f"длиннее {int(self.explore_max // 60)} мин у незнакомых исполнителей — {n_l}")
        return "отброшено " + ", ".join(parts) + ": " + ", ".join(self.rejected_examples)

    def candidates(self, search, max_searches: int = 4, errors: list | None = None):
        """Кандидаты по порядку: (кандидат) — пока снаружи не возьмут подходящий. search может
        бросить исключение (403, сбой) — это считается пустой выдачей, идём к следующему запросу."""
        done = 0
        seen_q = set()
        for q in self.queries():
            if done >= max_searches:
                return
            if q["query"].casefold() in seen_q:
                continue
            seen_q.add(q["query"].casefold())
            done += 1
            try:
                results = search(q["query"])
            except Exception as e:  # noqa: BLE001 — сбой поиска не должен ронять радио
                if errors is not None:
                    errors.append(f"поиск «{q['query']}»: {e}")
                continue
            if not results and errors is not None:
                errors.append(f"поиск «{q['query']}»: пусто")
            for c in self.filter(q, results):
                if c["id"] in self.tried:
                    continue
                self.tried.add(c["id"])
                yield c

    def accept(self, c: dict) -> None:
        """Кандидат взят в очередь — учитываем его в последовательности (для симуляций и тестов)."""
        self.seq.append(c["artist_key"])
        self.recent_ids.add(str(c["id"]))

    # ------------------------------------------------------------ жилы (1.6.3)
    def vein_tags(self) -> list[str]:
        """Метки для жил (б) — только из лайков хозяина и из меток контекста Хизер (prefs.own:
        music_context и mood). Подсказки по умолчанию и слова из названий роликов сюда не идут.
        С весами — по весу; метки с отрицательным весом и «избегать» не берём."""
        c = Counter()
        for a in self.liked.values():
            c.update(a["tags"])
        base = [t for t, _ in c.most_common()]
        if self.prefs is None:
            return base
        own = [t for t in (getattr(self.prefs, "own", None) or []) if isinstance(t, str) and t]
        pool = list(dict.fromkeys(own + base))
        avoid = set(getattr(self.prefs, "avoid", None) or [])
        pool = [t for t in pool if t not in avoid and self.prefs.tag(t) >= 0]
        return sorted(pool, key=lambda t: -round(self.prefs.tag(t), 3))

    def _artist_tag(self, a: dict) -> list[str]:
        """Метка дорожки из жилы любимого — его главная метка из лайков (с весами — лучшая для
        контекста): по ней потом считаются веса меток. Только из лайков, не из названий."""
        tags = [t for t, _ in a["tags"].most_common()]
        if tags and self.prefs is not None:
            tags = self.prefs.order_tags(tags)
        return tags[:1]

    @staticmethod
    def _vein(vkind: str, key: str, label: str, queries: list[str], artist=None, akey=None,
              tags=()) -> dict:
        return {"vein": f"{vkind}:{key}"[:VEIN_ID_MAX], "vkind": vkind, "label": str(label)[:60],
                "queries": queries, "kind": "liked" if vkind in ("artist", "albums") else "explore",
                "artist": artist, "key": akey, "tags": list(tags)}

    def _artist_searches(self, name: str, expanded: bool = False) -> list[str]:
        if self.singles:
            suffixes = ("instrumental", "official single") if expanded else ("official audio", "instrumental track")
        else:
            suffixes = ("album", "ep") if expanded else ("full album", "discography")
        return [f"{name} {suffix}" for suffix in suffixes]

    def favorite_single_veins(self, vstate: dict, *, expanded: bool = False) -> list[dict]:
        blocked = blocked_veins(vstate, self.now)
        artists = self.liked_order()
        if self.prefs:
            heard = [{"name": name, "key": key, "tags": Counter()} for key, name in self.prefs.names.items()
                     if key not in self.liked and name and self.prefs.radio_artist(key) >= 1.0]
            artists.extend(sorted(heard, key=lambda a: -self.prefs.radio_artist(a["key"])))
        if expanded:
            recent = Counter(rotation_key(key) for key in self.seq[-WINDOW:])
            artists.sort(key=lambda a: recent[rotation_key(a["key"])])
        out = []
        for a in artists:
            name, key = a["name"], a["key"]
            score = self.prefs.radio_artist(key) if self.prefs else 1.0
            if (not self.can_play(key) or key in self.disliked_artists or self.is_compilation(name)
                    or score < (0.01 if expanded else 1.0)):
                continue
            if expanded:
                queries = [f'{name} "Provided to YouTube by"', f"{name} official single"]
                vein = self._vein("tracks", f"{key}:published", name, queries, name, key, self._artist_tag(a))
            else:
                queries = [f"{name} official audio", f"{name} Topic songs"]
                vein = self._vein("artist", f"{key}:singles", name, queries, name, key, self._artist_tag(a))
            if vein["vein"] not in blocked:
                out.append(vein)
        return sorted(out, key=self.vein_pressure)

    def veins(self, vstate: dict | None = None) -> list[dict]:
        """Жилы по порядку предпочтения для этого подбора (без пустых и запрещённых до срока).
        vstate — содержимое state/radio_veins.json: veins {id: {until}} и discovered."""
        blocked = blocked_veins(vstate, self.now)
        # (а) любимые: в тройке — разные. Давность входит в оценку отдельных треков.
        liked = [a for a in self.liked_order() if self.can_play(a["key"]) and a["key"] not in self.triple_liked]
        if not self.singles or self.prefs is None:
            if self.singles:
                liked.sort(key=lambda a: self.queued_artists[a["key"]])
            liked.sort(key=lambda a: self.played_within(a["key"], VEIN_FRESH_SECONDS))
        va = [self._vein("artist", a["key"], a["name"],
                         self._artist_searches(a["name"]), a["name"], a["key"],
                         tags=self._artist_tag(a))
              for a in liked]
        # (б) метки: с какой начинать — по очереди (с весами — среди трёх лучших для контекста)
        tags = self.vein_tags()
        vb = []
        if tags:
            span = len(tags) if self.prefs is None else min(3, len(tags))
            s = self.radio_n % span
            order = tags[s:span] + tags[:s] + tags[span:]
            for i, t in enumerate(order):
                partner = order[(i + 1) % len(order)] if len(order) >= 2 else None
                qs = [f"{t} {partner} full album", f"{t} album"] if partner else [f"{t} full album", f"{t} album"]
                if self.singles:
                    qs = [f"{t} {partner or 'instrumental'} official audio", f"{t} instrumental track"]
                vb.append(self._vein("tag", t, t, qs, tags=[t] + ([partner] if partner else [])))
        # (в) новые исполнители, найденные в выдаче жил (а) и (б); свежие — первыми
        vc = []
        disc = (vstate or {}).get("discovered")
        if isinstance(disc, dict):
            for k, d in sorted(((k, d) for k, d in disc.items() if isinstance(d, dict)),
                               key=lambda p: -_num(p[1].get("t"))):
                name = " ".join(str(d.get("name") or "").split())[:60]
                if not name or artist_key(name) != k or k in self.taste_artists or self.is_compilation(name):
                    continue
                if not self.can_play(k) or self.played_within(k, VEIN_FRESH_SECONDS):
                    continue
                vc.append(self._vein("new", k, name, self._artist_searches(name), name, k))
        order = va + vb + vc if self.slot_kind() == "liked" else vc + vb + va
        return sorted((v for v in order if v["vein"] not in blocked), key=self.vein_pressure)

    def _discover(self, results: list, v: dict) -> None:
        """(в): автор нормальной дорожки («Исполнитель — Название», не под фильтром названий,
        нормальной длины), которого нет во вкусе, — кандидат в жилу «исследование». Одного
        названия мало: ещё нужна категория Music или канал этого исполнителя (свой, «… - Topic»,
        VEVO, Official), иначе любое «X – Y» с безвестного канала становилось бы жилой. Только
        имя исполнителя: ни меткой, ни лайком он не становится."""
        for c in results:
            title = c.get("title")
            if not duration_ok(c.get("duration")) or self.titles.match(title):
                continue
            if self.singles and not single_track(title, c.get("duration")):
                continue
            left = title_artist(title)
            k = artist_key(left)
            if len(k) < 2 or k in self.taste_artists or k == v.get("key") or k in self.discovered:
                continue
            if self.is_compilation(left):   # 1.7.0: «Relaxing Halo Music – …» — не исполнитель
                continue
            if not artist_evidence(c, k):
                continue
            self.discovered[k] = {"name": " ".join(left.split())[:60], "from": v["vein"]}

    def vein_candidates(self, search, vstate: dict | None = None, max_veins: int = VEINS_PER_PICK,
                        per_vein: int = VEIN_SEARCHES, last_query: str | None = None,
                        report: list | None = None, errors: list | None = None,
                        veins: list | None = None, stage: str = "main", accept=None):
        """Кандидаты по жилам: не больше max_veins жил, у каждой не больше per_vein поисков.
        Один запрос за подбор ищется один раз; первый поиск не повторяет last_query (последний
        поиск прежнего подбора). В report — по записи на жилу: {vein, label, vkind, queries,
        state: found | tried | empty | error, why}. empty — ни одного подходящего кандидата при
        ответившем поиске (пусто или всё отброшено): такую жилу снаружи закрывают на 6 часов.
        veins — готовый список жил (1.6.5: расширение), иначе self.veins(vstate); stage пишется
        в запись отчёта («main» или «expand»)."""
        report = self.vein_report if report is None else report
        seen_q = self._seen_q
        last = " ".join(str(last_query or "").casefold().split())
        first = True
        used = 0
        for v in (self.veins(vstate) if veins is None else veins):
            if used >= max_veins:
                return
            qs = [q for q in v["queries"] if q.casefold() not in seen_q]
            if first and last:
                # тот же запрос подряд — никогда: он уходит вторым, а если он единственный — пропуск
                qs = [q for q in qs if q.casefold() != last] + [q for q in qs if q.casefold() == last]
                if qs and qs[0].casefold() == last:
                    qs = []
            qs = qs[:per_vein]
            if not qs:
                continue
            used += 1
            rec = {"vein": v["vein"], "label": v["label"], "vkind": v["vkind"], "queries": [],
                   "state": "empty", "why": "", "stage": stage}
            report.append(rec)
            n_ok = n_res = n_title = got = 0
            rep0 = len(self.repeat_ids)
            example = None
            errs: list[str] = []
            for q in qs:
                seen_q.add(q.casefold())
                try:
                    results = search(q)
                except SearchInterrupted:
                    # поиск не выполнялся: жила не дослушана, last_query прежний, дальше не ищем
                    rec["state"], rec["why"], rec["short"] = "stopped", "подбор прерван", "подбор прерван"
                    return
                except Exception as e:  # noqa: BLE001 — сбой поиска не должен ронять радио
                    first = False
                    rec["queries"].append(q)
                    self.last_query = q
                    errs.append(str(e)[:120])
                    if errors is not None:
                        errors.append(f"поиск «{q}»: {e}")
                    continue
                first = False
                rec["queries"].append(q)
                self.last_query = q
                n_ok += 1
                results = [c for c in results or [] if isinstance(c, dict)]
                if not results:
                    if errors is not None:
                        errors.append(f"поиск «{q}»: пусто")
                    continue
                n_res += len(results)
                qd = {"kind": v["kind"], "artist": v["artist"], "key": v["key"], "query": q,
                      "tags": list(v["tags"]), "soft": v["vkind"] in ("artist", "tag", "albums")}
                for c in results:
                    rule = self.titles.match(c.get("title"), soft=self.soft_for(qd, c))
                    if rule:
                        n_title += 1
                        if example is None:
                            example = (str(c.get("title") or "")[:50], rule)
                if v["vkind"] in ("artist", "tag", "albums"):
                    self._discover(results, v)
                for c in self.filter(qd, results):
                    if c["id"] in self.tried or (accept is not None and not accept(c)):
                        continue
                    self.tried.add(c["id"])
                    got += 1
                    c["vein"] = v["vein"]
                    rec["state"], rec["why"] = "found", f"«{str(c.get('title') or '')[:50]}»"
                    yield c
            if got:
                rec["state"], rec["why"] = "tried", f"кандидаты не скачались или не подошли ({got})"
                rec["short"] = "кандидаты не скачались"
            elif not n_ok:
                rec["state"], rec["why"] = "error", "поиск не ответил" + (f": {errs[-1]}" if errs else "")
                rec["short"] = "поиск не ответил"
            else:
                n_rep = len(self.repeat_ids) - rep0
                rec["state"], rec["why"] = "empty", _empty_reason(n_res, n_title, example, n_rep)
                rec["short"] = ("пустая выдача" if not n_res else
                                "всё отброшено по названию (миксы, подборки)" if n_title >= n_res else
                                "всё уже звучало за неделю" if n_rep and n_title + n_rep >= n_res else
                                "ничего не подошло")

    # ------------------------------------------------------------ расширение жил (1.6.5)
    def _new_generation(self) -> list[dict]:
        """Жилы (в) из исполнителей, найденных в этом же подборе, — «ещё одно поколение»."""
        out = []
        for k, d in self.discovered.items():
            name = " ".join(str(d.get("name") or "").split())[:60]
            if not name or artist_key(name) != k or k in self.taste_artists or self.is_compilation(name):
                continue
            if not self.can_play(k) or self.played_within(k, VEIN_FRESH_SECONDS):
                continue
            out.append(self._vein("new", k, name, self._artist_searches(name), name, k))
        return out

    def expansion_veins(self, vstate: dict | None = None, used: set | None = None) -> list[dict]:
        """Жилы расширения по порядку из задания: другие любимые исполнители, метки, новые
        исполнители (из radio_veins.json и найденные в этом подборе), соседние альбомы любимых
        («<имя> album», «<имя> ep» — жила albums:<ключ>, закрывается отдельно от artist:<ключ>).
        Без жил из used (уже пробованных в этом подборе) и закрытых до срока. Правила
        разнообразия те же: кого нельзя по ним, того нет и здесь."""
        used = set(used or ())
        blocked = blocked_veins(vstate, self.now)
        base = self.veins(vstate)
        liked = [a for a in self.liked_order() if self.can_play(a["key"]) and a["key"] not in self.triple_liked]
        va = [v for v in base if v["vkind"] == "artist"]
        vb = [v for v in base if v["vkind"] == "tag"]
        vc = [v for v in base if v["vkind"] == "new"] + self._new_generation()
        vd = [self._vein("tracks" if self.singles else "albums", a["key"], a["name"],
                         self._artist_searches(a["name"], expanded=True),
                         a["name"], a["key"], tags=self._artist_tag(a)) for a in liked]
        out = []
        for v in va + vb + vc + vd:
            if v["vein"] in used or v["vein"] in blocked:
                continue
            used.add(v["vein"])
            out.append(v)
        return out

    def expand_candidates(self, search, vstate: dict | None = None, max_veins: int = EXPAND_VEINS,
                          per_vein: int = VEIN_SEARCHES, report: list | None = None,
                          errors: list | None = None):
        """Кандидаты расширения, когда основные жилы ничего не дали: не больше max_veins жил на
        все круги; второй круг — новые исполнители, найденные в первом. Запросы, уже искавшиеся в
        этом подборе, не повторяются. Отчёт — в тот же vein_report (stage = "expand")."""
        report = self.vein_report if report is None else report
        left = max_veins
        for _ in range(EXPAND_GENERATIONS):
            if left <= 0:
                return
            veins = self.expansion_veins(vstate, {r["vein"] for r in report})
            if not veins:
                return
            n0 = len(report)
            yield from self.vein_candidates(search, vstate, max_veins=left, per_vein=per_vein,
                                            report=report, errors=errors, veins=veins, stage="expand")
            new = report[n0:]
            if not new or any(r.get("state") == "stopped" for r in new):
                return
            left -= len(new)

    def played_sets(self, seconds: float = FALLBACK_SECONDS, with_queue: bool = True) -> tuple[set, set]:
        """Что играло последние seconds (история и текущая), а с with_queue — и что стоит в
        очереди: (id роликов, ключи «исполнитель название»). Одно и то же окно для запасного
        плана (Context.fallback) и для проверки его записей в запасе (check_queue)."""
        edge = self.now - seconds
        ids: set[str] = set()
        keys: set[str] = set()
        for h in self.history:
            if _num(h.get("t")) > edge:
                if h.get("id"):
                    ids.add(str(h["id"]))
                keys |= _entry_keys(h)
        for e in (self.queue if with_queue else []) + ([self.current] if self.current else []):
            if e.get("id"):
                ids.add(str(e["id"]))
            keys |= _entry_keys(e)
        keys.discard("")
        return ids, keys

    def _like_entries(self):
        """Лайки хозяина от самого свежего как кандидаты: без «не зашло», без подборок под
        фильтром названий и только те, кого пускают правила разнообразия. → (запись, ключ
        названия) по одной на дорожку."""
        seen: set[str] = set()
        for x in sorted(self.likes, key=lambda x: -(signal_time(x) or 0.0)):
            name = " ".join(str(x.get("artist") or "").split())[:100]
            k = artist_key(name)
            title = " ".join(str(x.get("title") or "").split())[:200]
            query = " ".join(str(x.get("query") or "").split())[:200] or " ".join(f"{name} {title}".split())
            vid = x.get("id") if isinstance(x.get("id"), str) and MEDIA_ID_RE.fullmatch(x["id"]) else None
            if not k or k in self.disliked_artists or not (vid or query):
                continue
            tk = _track_key(title or query, name)
            if (vid or tk) in seen:
                continue
            if self.titles.match(title or query, soft=True):   # 1.7.0: лайк хозяина — мягко
                continue                    # фильтр названий не ослабляется и здесь
            if self.singles and not single_title(title or query):
                continue
            if self.singles and x.get("duration") is not None and not single_track(title or query, x["duration"]):
                continue
            if self.disliked_track({"id": vid, "title": title or query, "artist": name}):
                continue
            if not self.can_play(k):
                continue
            seen.add(vid or tk)
            yield {"id": vid, "title": title or query, "artist": name, "artist_key": k,
                   "kind": "liked", "query": query, "tags": tag_words(x.get("tags"))[:5]}, tk

    def fallback(self, seconds: float = FALLBACK_SECONDS) -> list[dict]:
        """Запасной план, когда жилы (и расширение) ничего не дали: лайки хозяина от самого
        свежего — дорожки и альбомы, которые не играли последние seconds (1.6.5: неделю; история,
        текущая и очередь — по id и по нормализованному названию). Те же «не зашло», фильтр
        названий и правила разнообразия."""
        ids, keys = self.played_sets(seconds)
        out = []
        for c, tk in self._like_entries():
            if (c["id"] and c["id"] in ids) or tk in keys:
                self.repeat_ids.add(c["id"] or f"k:{tk}")
                continue
            self.fresh_ids.add(c["id"] or f"k:{tk}")
            out.append({**c, "vein": "fallback", "fallback": True})
        return out

YT_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
MEDIA_ID_RE = re.compile(r"(?:[A-Za-z0-9_-]{11}|sc-[A-Za-z0-9_-]{1,60})")


class SearchInterrupted(Exception):
    """Поиск жил прерван снаружи (радио выключили, началась запись экрана): эта и следующие
    жилы не дослушаны и пустыми не считаются."""


def artist_evidence(c: dict, key: str) -> bool:
    """Кроме названия — категория Music или канал самого исполнителя (свой, Topic, VEVO, Official)."""
    cats = c.get("categories")
    if isinstance(cats, (list, tuple)) and any(str(x).strip().casefold() == "music" for x in cats):
        return True
    ck, _ = channel_info(c.get("channel"))
    return bool(ck) and ck == key
VEIN_KINDS = {"artist": "исполнитель", "tag": "метка", "new": "новый исполнитель",
              "albums": "другие альбомы", "tracks": "другие треки"}


def _num(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if f == f and abs(f) != float("inf") else 0.0


def blocked_veins(vstate: dict | None, now: float) -> set[str]:
    """Жилы, закрытые до срока (пустые 6 часов, «не зашло» — сутки)."""
    veins = (vstate or {}).get("veins")
    if not isinstance(veins, dict):
        return set()
    return {vid for vid, v in veins.items() if isinstance(v, dict) and _num(v.get("until")) > now}


def _empty_reason(n_res: int, n_title: int, example, n_rep: int = 0) -> str:
    if not n_res:
        return "пустая выдача"
    if n_title >= n_res:
        s = f"все {n_res} отброшены по названию (миксы, подборки)"
    elif n_rep and n_title + n_rep >= n_res:
        s = f"из {n_res}: {n_rep} уже звучали за неделю" + (f", {n_title} отброшены по названию" if n_title else "")
    elif n_title or n_rep:
        s = (f"из {n_res}: " + ", ".join(p for p in (f"{n_title} отброшены по названию" if n_title else "",
                                                       f"{n_rep} звучали за неделю" if n_rep else "") if p)
             + ", прочие не подошли")
    else:
        s = f"из {n_res} ничего не подошло (не музыка, повторы, чужой исполнитель)"
    if example:
        s += f", напр. «{example[0][:40]}» ({example[1]})"
    return s


def vein_label(rec: dict) -> str:
    return f"{VEIN_KINDS.get(rec.get('vkind'), 'жила')} «{str(rec.get('label') or '')[:40]}»"


def veins_summary(report: list, head: str, limit: int = 240) -> str:
    """Одна строка для music_status: сначала главное (head — чем кончился подбор), потом
    отброшенные жилы, сгруппированные по причине (пустые — с пометкой «закрыты на 6 ч»), в
    порядке попыток. Не длиннее limit знаков."""
    groups: dict[str, list[str]] = {}
    for r in report or []:
        if r.get("state") == "found":
            continue
        why = str(r.get("short") or r.get("why") or "?")
        if r.get("state") == "empty":
            span = (f"{DISCOVERED_KEEP // 86400} дн" if r.get("vkind") == "new"
                    else f"{VEIN_EMPTY_SECONDS // 3600} ч")
            why = f"закрыты на {span}, {why}"
        groups.setdefault(why, []).append(f"«{str(r.get('label') or '')[:30]}»")
    parts = [f"{why}: {', '.join(names)}" for why, names in groups.items()]
    s = head + ("; отброшены жилы — " + "; ".join(parts) if parts else "")
    s = " ".join(s.split())
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _in_history(current: dict, history: list) -> bool:
    """Записана ли текущая дорожка в историю (при старте пишется запись с t = started_at)."""
    st = current.get("started_at")
    if st is None:
        return bool(history) and bool(current.get("id")) and history[-1].get("id") == current.get("id")
    return any(h.get("t") == st for h in history[-3:])


def _entry_keys(e: dict) -> set[str]:
    """Ключи «исполнитель название» записи очереди: по подписи, по тому, что нашлось (found), и
    по запросу — дорожка из очереди не должна прийти второй раз под другим названием."""
    out = {_track_key(e.get(f), e.get("artist")) for f in ("title", "found") if e.get(f)}
    if not out and e.get("query"):
        out.add(_track_key(e.get("query"), e.get("artist")))
    if e.get("recording_mbid"):
        out.add(f"mbid:{e['recording_mbid']}")
    if e.get("catalog_id"):
        out.add(f"catalog:{e['catalog_id']}")
    if e.get("source_id"):
        out.add(f"source:{e['source_id']}")
    if str(e.get("id") or "").startswith("sc-"):
        out.add(f"source:{e['id']}")
    if e.get("audio_key"):
        out.add(f"audio:{e['audio_key']}")
    return out - {""}


def check_queue(ctx: Context, queue: list) -> list[str]:
    """Радийные записи очереди, которые нарушают правила по реальной последовательности →
    их uid. ctx — Context с историей и текущей, но с пустой очередью: очередь проходим здесь по
    порядку, и каждая запись (ручная тоже) становится частью последовательности для следующих.
    Правила те же, что при подборе: «не зашло», 2 подряд и 3 из 12, после альбома — другой
    исполнитель, без повторов за неделю (1.6.5) и дублей в очереди. Ручные записи не
    проверяются и не убираются — только учитываются."""
    seq = list(ctx.seq)
    ids = set(ctx.recent_ids)
    keys = set(ctx.recent_keys)
    bad: list[str] = []
    first = True
    for e in queue or []:
        if not isinstance(e, dict):
            continue
        k = artist_key(e.get("artist"))
        vid = str(e.get("id")) if e.get("id") else None
        if e.get("radio"):
            # ключ по подписи из выдачи (title) — тот же, что проверял подбор
            if (ctx.disliked_track(e) or not allowed(k, seq, avoid_cycle=ctx.avoid_artist_cycles)
                    or (first and k and k in ctx.blocked)
                    or vid in ids or _entry_keys(e) & keys):
                bad.append(str(e.get("uid")))
                continue
        seq.append(k)
        if vid:
            ids.add(vid)
        keys |= _entry_keys(e)
        first = False
    return bad


def advance_counters(radio_n: int, triple_liked: list, picked: dict) -> tuple[int, list]:
    """Счётчики 2:1 после удачного подбора: номер подбора и любимые в текущей тройке."""
    slot = radio_n % EXPLORE_EVERY
    triple = [] if slot == 0 else list(triple_liked or [])
    if picked.get("kind") == "liked":
        triple.append(picked.get("artist_key"))
    return radio_n + 1, triple


def shares(history: list, last: int = SHARE_LAST) -> tuple[int, list[tuple[str, int]]]:
    """Доля исполнителей за последние last дорожек → (сколько дорожек, [(имя, штук)])."""
    hist = sorted((h for h in history or [] if isinstance(h, dict)), key=lambda h: float(h.get("t") or 0))
    hist = hist[-last:]
    c = Counter()
    names = {}
    for h in hist:
        k = artist_key(h.get("artist")) or "?"
        c[k] += 1
        names.setdefault(k, str(h.get("artist") or "неизвестный исполнитель")[:60])
    return len(hist), [(names[k], n) for k, n in c.most_common()]


def _play_keys(h: dict) -> set[str]:
    keys = _entry_keys(h)
    if h.get("id"):
        keys.add(f"id:{h['id']}")
    return keys


def week_tracks(history: list, now: float, seconds: float = REPEAT_SECONDS) -> int:
    """1.6.5: сколько разных дорожек в окне недели (одна дорожка — по id или по названию)."""
    keys: set[str] = set()
    n = 0
    for h in history or []:
        if not isinstance(h, dict) or not 0 <= now - _num(h.get("t")) < seconds:
            continue
        play = _play_keys(h)
        if not (play & keys):
            n += 1
        keys |= play
    return n


def repeat_share(history: list, now: float, last: int = SHARE_LAST,
                 seconds: float = REPEAT_SECONDS, source: str | None = None) -> tuple[int, int]:
    """1.6.5: доля повторов за неделю для music_taste. Берутся последние last прослушиваний за
    неделю; повтор — если та же дорожка (id или название) уже звучала за 7 суток до него (по всей
    истории). → (сколько прослушиваний, сколько из них повторы)."""
    hist = sorted((h for h in history or [] if isinstance(h, dict)), key=lambda h: _num(h.get("t")))
    keys = [_play_keys(h) for h in hist]
    idx = [i for i, h in enumerate(hist) if 0 <= now - _num(h.get("t")) < seconds
           and (source is None or h.get("source") == source)][-last:]
    dupes = 0
    for i in idx:
        t = _num(hist[i].get("t"))
        for j in range(i - 1, -1, -1):
            if t - _num(hist[j].get("t")) >= seconds:
                break
            if keys[i] & keys[j]:
                dupes += 1
                break
    return len(idx), dupes
