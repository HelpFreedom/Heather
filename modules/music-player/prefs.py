"""Динамические веса вкуса и контекст — чистые функции, без сети, файлов и процессов.

Сигналы (всё лежит в state/taste.json). Ниже базовые веса для контекста и плейлистов:
  like     — music_like, сильный плюс (+3);        запись в "likes" (+ поля t и ctx);
  dislike  — music_dislike, сильный минус (−4);    запись в "dislikes" (+ t и ctx);
  finish   — дорожка дослушана до конца, слабый плюс (+0,5);  запись в "events";
  skip     — music_next или переход раньше 60 с после старта, слабый минус (−0,5); "events".
Старые записи без t берут время из date (полдень), без ctx — участвуют только в общих весах.

Вес исполнителя и метки = сумма вкладов сигналов, каждый вклад затухает с полураспадом
30 дней. Каждый следующий лайк (и каждое следующее дослушивание) того же исполнителя весит
меньше: самый свежий — полностью, следующий ×0,6, потом ×0,36… Итог обрезается потолком ±6.
Метка получает те же вклады, что исполнитель сигнала (метки берутся из сигнала).

Контекст сигнала: время суток (утро 5–11, день 11–17, вечер 17–23, ночь 23–5), выходной ли,
метки контекста от Хизер (music_context), app_id активного окна (только класс приложения),
был ли ввод, идёт ли таймер сна. Из app_id и меток выводится «занятие»: работа (терминал,
редактор или метка вроде «работа над постом»).

Подбор: если в похожем контексте набралось не меньше CTX_MIN сигналов, оценка =
общий вес + 2 × вес в этом контексте (ночью побеждает то, что заходило ночью). Иначе —
общий вес плюс подсказки по умолчанию (ночь и таймер сна — тихое; утро — светлое; работа —
инструментал без слов; вечер выходного — теплее). Веса только упорядочивают кандидатов:
жёсткие правила разнообразия в radio.py проверяются отдельно и всегда.

Радио отдельных треков использует radio_vote и radio_feedback: для него учитываются доля
прослушанного, музыкальные метки записи, источник подбора и похожесть на недавние реакции.
"""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict

import radio

HALF_LIFE_DAYS = 30.0
BASE = {"like": 3.0, "dislike": -4.0, "finish": 0.5, "skip": -0.5}
DIMINISH = 0.6               # каждый следующий лайк тому же исполнителю
ARTIST_CAP = 6.0
TAG_CAP = 6.0
CTX_MIN = 3                  # столько сигналов в похожем контексте — уже «данных достаточно»
CTX_BOOST = 2.0
MATCH_MIN = 1.5              # порог похожести контекстов
HINT_BONUS = 1.0             # за каждую совпавшую метку подсказки (не больше двух)
AVOID_PENALTY = 1.5
EVENTS_MAX = 1000
SKIP_SECONDS = 60.0
SESSION_HALF_LIFE = 30 * 60
SESSION_WINDOW = 3 * 3600
GENERIC_TAGS = frozenset({"electronic", "electronica", "instrumental", "music", "rock", "pop"})
ARTIST_SIGNAL = {"like": 0.85, "dislike": 0.35, "finish": 0.6, "skip": 0.45}
GENRE_HISTORY = 30 * 86400
GENRE_ALIASES = {
    tag: family for family, terms in {
        "hip hop": ("hip hop", "hip-hop", "hiphop", "instrumental hip hop", "lo-fi hip hop",
                    "boom bap", "rap"),
        "drum and bass": ("drum and bass", "drum & bass", "drum n bass", "drum'n'bass",
                          "minimal drum and bass", "liquid drum and bass", "jungle"),
        "techno": ("techno", "industrial techno", "hard techno", "minimal techno", "ambient techno"),
        "metal": ("metal", "heavy metal", "alternative metal", "nu metal", "metalcore",
                  "industrial metal", "death metal", "black metal"),
        "hard rock": ("hard rock", "post-grunge"),
        "post-rock": ("post-rock", "post rock"),
        "jazz": ("jazz", "smooth jazz", "nu jazz", "modern jazz", "contemporary jazz"),
        "funk": ("funk", "jazz funk", "jazz-funk", "p-funk"),
        "classical": ("classical", "modern classical", "neoclassical", "neo-classical"),
        "drone": ("drone", "drone ambient", "ambient drone", "dark ambient"),
        "vaporwave": ("vaporwave", "barber beats", "mallsoft"),
    }.items() for tag in terms
}

DAYPARTS = {"morning": "утро", "day": "день", "evening": "вечер", "night": "ночь"}

# Терминалы и редакторы: «работа» (только класс приложения, app_id)
WORK_APPS = {
    "kitty", "foot", "alacritty", "wezterm", "org.wezfurlong.wezterm", "ghostty", "com.mitchellh.ghostty",
    "konsole", "xterm", "st", "gnome-terminal", "org.gnome.terminal", "terminator", "tilix",
    "code", "code-oss", "codium", "vscodium", "cursor", "zed", "dev.zed.zed", "emacs", "neovide",
    "nvim", "gvim", "kate", "org.kde.kate", "gedit", "org.gnome.texteditor", "sublime_text",
    "jetbrains-pycharm", "jetbrains-idea", "jetbrains-clion", "jetbrains-webstorm", "obsidian",
    "libreoffice", "libreoffice-writer", "freecad", "org.freecad.freecad", "kicad", "blender",
    "kadr", "datum", "slojka", "elegooslicer", "orcaslicer", "prusa-slicer",
}

# Метки контекста Хизер (по-русски, свободно) → метки музыки (английские, как в radio.TAG_EN)
CTX_WORDS = [
    ("работ", ["focus", "instrumental"]), ("пост", ["focus", "instrumental"]),
    ("код", ["focus", "instrumental"]), ("сосредоточ", ["focus", "instrumental"]),
    ("тяжёл", ["calm"]), ("тяжел", ["calm"]), ("устал", ["calm"]), ("спокой", ["calm"]),
    ("грус", ["calm", "melodic"]), ("сон", ["calm", "sleep"]), ("сном", ["calm", "sleep"]),
    ("спат", ["calm", "sleep"]), ("засып", ["calm", "sleep"]),
    ("гуля", ["upbeat"]), ("прогул", ["upbeat"]), ("бодр", ["upbeat"]), ("энерг", ["upbeat"]),
    ("светл", ["uplifting"]), ("радост", ["uplifting"]), ("весел", ["uplifting"]),
    ("кино", ["chillout"]), ("отдых", ["chillout"]), ("вечер", ["warm"]), ("уют", ["warm"]),
    ("дожд", ["rain", "calm"]), ("ноч", ["night", "calm"]), ("утр", ["uplifting"]),
    ("игр", ["soundtrack"]), ("чтени", ["calm", "instrumental"]),
]

ACTIVITIES = {"work": "работа", "walk": "прогулка", "rest": "отдых", "talk": "разговор"}
HINTS = {
    "walk": (["upbeat", "rhythm", "melodic"], []),
    "talk": (["instrumental", "calm", "ambient"], ["lyrics", "vocal"]),
    "rest": (["chillout", "warm", "calm"], []),
    "sleep": (["calm", "ambient", "sleep"], ["rock", "post-punk", "beat", "upbeat", "metal", "drum and bass"]),
    "night": (["calm", "night", "ambient"], ["metal"]),
    "morning": (["uplifting", "light", "melodic"], []),
    "work": (["instrumental", "focus", "ambient"], ["vocal", "lyrics"]),
    "weekend_evening": (["warm", "chillout", "jazz"], []),
    "evening": (["calm", "melodic"], []),
}


# ====================================================================== контекст
def daypart(hour: int) -> str:
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 17:
        return "day"
    if 17 <= hour < 23:
        return "evening"
    return "night"


def ctx_tag_key(tag) -> str:
    return " ".join(str(tag or "").casefold().split())[:40]


def ctx_music_tags(tags) -> list[str]:
    """Метки контекста Хизер → английские метки музыки (для запросов и подсказок)."""
    out: list[str] = []
    for tag in tags or []:
        s = ctx_tag_key(tag)
        words = radio.tag_words([s])
        for w in words:
            if w not in out:
                out.append(w)
        for stem, music in CTX_WORDS:
            if any(part.startswith(stem) for part in s.replace(",", " ").split()):
                for w in music:
                    if w not in out:
                        out.append(w)
    return out


def snapshot(t: float, app=None, input_active=None, tags=None, sleep: bool = False) -> dict:
    """Контекст на момент сигнала или подбора. app — только app_id (класс приложения)."""
    lt = time.localtime(t)
    tags = [ctx_tag_key(x) for x in (tags or []) if ctx_tag_key(x)][:8]
    app = str(app).casefold()[:64] if app else None
    activity = next(iter(activity_from_tags(tags)), None)
    if not activity and app in WORK_APPS and input_active is not False:
        activity = "work"
    return {"daypart": daypart(lt.tm_hour), "weekend": lt.tm_wday >= 5, "tags": tags, "app": app,
            "input": input_active if isinstance(input_active, bool) else None,
            "activity": activity, "sleep": bool(sleep)}


def activity_from_tags(tags) -> set[str]:
    for tag in tags or []:
        for word in ctx_tag_key(tag).split():
            for activity, stems in (("talk", ("разговор", "бесед", "общаем", "звонок")),
                                    ("walk", ("прогул", "гуля", "идём пеш")),
                                    ("rest", ("отдых", "отдыха", "расслаб"))):
                if word.startswith(stems):
                    return {activity}
    m = set(ctx_music_tags(tags))
    return {"work"} if "focus" in m else set()


def similarity(a: dict | None, b: dict | None) -> float:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return 0.0
    s = 0.0
    if a.get("daypart") and a.get("daypart") == b.get("daypart"):
        s += 1.5
    if a.get("weekend") is not None and a.get("weekend") == b.get("weekend"):
        s += 0.5
    if a.get("activity") in ACTIVITIES and a["activity"] == b.get("activity"):
        s += 1.5
    if a.get("sleep") and b.get("sleep"):
        s += 1.0
    shared = set(ctx_music_tags(a.get("tags"))) & set(ctx_music_tags(b.get("tags")))
    s += min(2.0, float(len(shared)))
    return s


def matches(sig_ctx: dict | None, now_ctx: dict | None) -> bool:
    return similarity(sig_ctx, now_ctx) >= MATCH_MIN


def hint_key(ctx: dict | None) -> str | None:
    if not isinstance(ctx, dict):
        return None
    if ctx.get("daypart") == "night" and ctx.get("sleep"):
        return "sleep"
    if ctx.get("activity") in ACTIVITIES:
        return ctx["activity"]
    if ctx.get("daypart") == "morning":
        return "morning"
    if ctx.get("daypart") == "evening" and ctx.get("weekend"):
        return "weekend_evening"
    if ctx.get("sleep"):
        return "sleep"
    if ctx.get("daypart") == "night":
        return "night"
    if ctx.get("daypart") == "evening":
        return "evening"
    return None


def describe(ctx: dict | None) -> str:
    if not isinstance(ctx, dict):
        return "без контекста"
    parts = [DAYPARTS.get(ctx.get("daypart"), "?"), "выходной" if ctx.get("weekend") else "будни"]
    if ctx.get("activity") in ACTIVITIES:
        parts.append(ACTIVITIES[ctx["activity"]])
    if ctx.get("app"):
        parts.append(str(ctx["app"])[:30])
    if ctx.get("sleep"):
        parts.append("таймер сна")
    if ctx.get("tags"):
        parts.append("«" + ", ".join(ctx["tags"][:3]) + "»")
    return ", ".join(parts)


# ====================================================================== сигналы и веса
def _date_t(date) -> float | None:
    try:
        return time.mktime(time.strptime(str(date)[:10] + " 12", "%Y-%m-%d %H"))
    except (ValueError, OverflowError):
        return None


def signals(taste: dict) -> list[dict]:
    """Все сигналы по времени: {t, kind, key, name, tags (англ. метки), ctx}."""
    out = []
    for kind, field in (("like", "likes"), ("dislike", "dislikes"), (None, "events")):
        rows = taste.get(field)
        for x in rows if isinstance(rows, list) else []:
            if not isinstance(x, dict):
                continue
            k = kind or x.get("kind")
            if not isinstance(k, str) or k not in BASE:
                continue
            try:
                t = float(x["t"])
            except (KeyError, TypeError, ValueError):
                t = _date_t(x.get("date"))
            if t is None or not math.isfinite(t):
                continue
            key = radio.artist_key(x.get("artist"))
            tags = radio.tag_words(x.get("tags"))
            if not key and not tags and not (x.get("id") or x.get("recording_mbid")):
                continue
            out.append({"t": t, "kind": k, "key": key, "name": str(x.get("artist") or "")[:100],
                        "tags": tags, "ctx": x.get("ctx") if isinstance(x.get("ctx"), dict) else None,
                        "title": str(x.get("title") or "")[:120], "entry": x})
    out.sort(key=lambda s: s["t"])
    return out


def decay(age_seconds: float) -> float:
    return 0.5 ** (max(0.0, age_seconds) / (HALF_LIFE_DAYS * 86400))


def contributions(sigs: list[dict], now: float) -> list[tuple[dict, float]]:
    """(сигнал, вклад) с затуханием и убыванием повторных лайков и дослушиваний."""
    rank: Counter = Counter()
    out = []
    for s in sorted(sigs, key=lambda s: -s["t"]):        # самый свежий — полный вес
        c = BASE[s["kind"]] * decay(now - s["t"])
        if s["kind"] == "skip":
            entry = s.get("entry") or {}
            listened = entry.get("listened_seconds")
            if isinstance(listened, (int, float)):
                c *= 1.5 if listened < SKIP_SECONDS else 0.25
        if s["kind"] in ("like", "finish") and s["key"]:
            c *= DIMINISH ** rank[(s["key"], s["kind"])]
            rank[(s["key"], s["kind"])] += 1
        out.append((s, c))
    out.sort(key=lambda p: p[0]["t"])
    return out


def weights(sigs: list[dict], now: float) -> tuple[dict, dict]:
    """→ ({исполнитель: вес}, {метка: вес}) с потолком."""
    artists: dict = defaultdict(float)
    tags: dict = defaultdict(float)
    for s, c in contributions(sigs, now):
        if s["key"]:
            artists[s["key"]] += c
        for t in s["tags"]:
            tags[t] += c
    return ({k: max(-ARTIST_CAP, min(ARTIST_CAP, v)) for k, v in artists.items()},
            {k: max(-TAG_CAP, min(TAG_CAP, v)) for k, v in tags.items()})


def listened_fraction(entry: dict) -> float | None:
    fraction = entry.get("listened_fraction")
    if isinstance(fraction, (int, float)) and math.isfinite(fraction) and 0 <= fraction <= 1:
        return float(fraction)
    seconds, length = entry.get("listened_seconds"), entry.get("duration")
    if (isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0
            and isinstance(length, (int, float)) and math.isfinite(length) and length > 0):
        return min(1.0, seconds / length)
    return None


def radio_vote(signal: dict) -> float:
    """Явные отметки сильнее дослушивания. Значение пропуска зависит от доли прослушанного."""
    kind = signal["kind"]
    if kind != "skip":
        if kind == "finish":
            fraction = listened_fraction(signal["entry"])
            return 1.0 if fraction is None else min(1.0, max(0.0, (fraction - 0.5) * 2))
        return {"like": 6.0, "dislike": -7.0}[kind]
    entry = signal["entry"]
    fraction = listened_fraction(entry)
    vote = -0.6 if fraction is None else -2.4 + 3.2 * fraction
    return vote * 0.5 if vote < 0 and entry.get("how") == "play" else vote


def _same_play(a: dict, b: dict) -> bool:
    first, second = a["entry"].get("started_at"), b["entry"].get("started_at")
    if first is not None and second is not None:
        return first == second
    return abs(a["t"] - b["t"]) <= 12 * 60  # старые реакции без отметки начала


def _catalog_features(pools: dict) -> dict:
    recordings: dict = defaultdict(lambda: {"tags": set(), "pools": set()})
    for name, pool in pools.items():
        if not isinstance(pool, dict):
            continue
        tracks = pool.get("tracks")
        for item in tracks if isinstance(tracks, list) else []:
            if isinstance(item, dict) and isinstance(item.get("recording_mbid"), str):
                for key in radio._entry_keys(item):
                    rec = recordings[key]
                    rec["tags"].update(radio.tag_words(item.get("tags")))
                    rec["pools"].add(name)
    return recordings


def _record_features(entry: dict, recordings: dict) -> tuple[set[str], set[str]]:
    tags = set(radio.tag_words(entry.get("feature_tags", entry.get("tags") if entry.get("recording_mbid") else [])))
    pools: set[str] = set()
    for key in radio._entry_keys(entry):
        rec = recordings.get(key)
        if rec:
            tags.update(rec["tags"])
            pools.update(rec["pools"])
    return tags, pools


def _radio_ratings(sigs: list[dict], now: float, ctx: dict | None, history: list,
                   recordings: dict) -> tuple[dict, set, set, set]:
    played = {e["id"]: e for e in history if e.get("id")}

    by_track: dict = defaultdict(list)
    for s in sigs:
        if s["kind"] in ("like", "dislike"):
            for key in radio._play_keys(s["entry"]):
                by_track[key].append(s)

    explicit, implicit, recent = defaultdict(float), defaultdict(float), defaultdict(float)
    genre_votes = defaultdict(lambda: defaultdict(set))
    pool_votes = defaultdict(dict)
    exact_likes = set()
    for s in sigs:
        entry = s["entry"]
        track_keys = radio._play_keys(entry)
        marked = s["kind"] in ("like", "dislike")
        if s["kind"] == "like":
            exact_likes.update(track_keys)
        if not marked and any(_same_play(s, vote) for key in track_keys for vote in by_track.get(key, ())):
            continue
        play = played.get(entry.get("id"), {})
        if any(radio.non_music_video(title) for title in (entry.get("title"), play.get("found"))):
            continue
        tags, known_pools = _record_features(entry, recordings)
        hist_tags, hist_pools = _record_features(play, recordings)
        tags.update(hist_tags)
        known_pools.update(hist_pools)
        pool = entry.get("catalog_pool") or play.get("catalog_pool")
        if not pool and len(known_pools) == 1:
            pool = next(iter(known_pools))
        if entry.get("tags_source") == "user" or (entry.get("recording_mbid") and not entry.get("tags_source")):
            tags.update(s["tags"])
        dimensions = {("track", k): 1.0 for k in track_keys}
        if s["key"]:
            scale = 0.85 if marked and entry.get("scope") == "artist" else ARTIST_SIGNAL[s["kind"]]
            dimensions["artist", s["key"]] = scale
        if pool:
            dimensions["pool", pool] = 0.65
        for tag in tags - GENERIC_TAGS:
            dimensions["tag", tag] = 0.60
        # Метки старых записей могли прийти от поискового запроса. Их вклад ограничен.
        if marked and not entry.get("tags_source"):
            for tag in set(s["tags"]) - GENERIC_TAGS:
                dimensions.setdefault(("tag", tag), 0.18)
        age = max(0.0, now - s["t"])
        value = radio_vote(s)
        families = {GENRE_ALIASES[tag] for tag in tags if tag in GENRE_ALIASES}
        if age < GENRE_HISTORY and pool and track_keys:
            track = radio._track_key(entry.get("title"), entry.get("artist")) or min(track_keys)
            vote = -1 if value <= -1.65 else 2 if s["kind"] == "like" else 0.5 if s["kind"] == "finish" else 0
            votes = pool_votes[pool]
            if marked or not votes.get(track, (False, 0))[0]:
                votes[track] = (marked, vote)
        if age < GENRE_HISTORY and s["key"] and track_keys and (marked or value >= 0.5):
            track = radio._track_key(entry.get("title"), entry.get("artist")) or min(track_keys)
            for family in families:
                genre_votes[family][s["kind"]].add((s["key"], track))
        for family in families:
            dimensions["tag", family] = 0.60
        within_session = age < SESSION_WINDOW and (ctx is None or s["ctx"] is None or matches(s["ctx"], ctx))
        for dimension, scale in dimensions.items():
            # Одно удачное прослушивание не закрепляет всю подборку на месяц.
            factor = decay(age) if marked or dimension[0] == "track" else 0.5 ** (age / (2 * 86400))
            (explicit if marked else implicit)[dimension] += value * scale * factor
            if within_session and dimension[0] != "track":
                recent[dimension] += value * scale * 0.5 ** (age / SESSION_HALF_LIFE)
    ratings = {key: max(-12.0, min(12.0, explicit[key])) + max(-3.0, min(3.0, implicit[key]))
               + max(-5.0, min(5.0, recent[key])) for key in explicit.keys() | implicit.keys() | recent.keys()}
    avoided = set()
    for family, votes in genre_votes.items():
        bad = votes["dislike"]
        heard = (votes["finish"] | votes["skip"]) - bad - votes["like"]
        if len(bad) >= 3 and len({artist for artist, _ in bad}) >= 2 \
                and len(bad) > 2 * len(votes["like"]) + len(heard) / 2:
            avoided.add(family)
    poor_pools = {name for name, votes in pool_votes.items()
                  if sum(v < 0 for _, v in votes.values()) >= 2 and sum(v for _, v in votes.values()) < 0}
    return ratings, avoided, exact_likes, poor_pools


class Prefs:
    """Оценки для порядка кандидатов в radio.Context."""

    def __init__(self, taste: dict, now: float, ctx: dict | None = None, extra_tags=None, *,
                 history=None, pools=None):
        self.now = now
        self.ctx = ctx
        self.sigs = signals(taste)
        self.recordings = _catalog_features(pools or {})
        self.radio_ratings, self.avoided_genres, self.exact_likes, self.poor_pools = _radio_ratings(
            self.sigs, now, ctx, history or [], self.recordings)
        self.artists, self.tags = weights(self.sigs, now)
        self.names = {s["key"]: s["name"] for s in self.sigs if s["key"] and s["name"]}
        # метки исполнителя — из всех его сигналов (для подсказок)
        self.artist_tags: dict = defaultdict(set)
        self.track_weights: dict = defaultdict(float)
        for sig, score in contributions(self.sigs, now):
            entry = sig["entry"]
            for key in radio._entry_keys(entry):
                self.track_weights[key] += score
        for s in self.sigs:
            if s["key"]:
                self.artist_tags[s["key"]].update(s["tags"])
        matched = [s for s in self.sigs if ctx is not None and matches(s["ctx"], ctx)]
        self.ctx_count = len(matched)
        self.enough = self.ctx_count >= CTX_MIN
        self.ctx_artists, self.ctx_tags = weights(matched, now) if matched else ({}, {})
        hk = hint_key(ctx)
        prefer, avoid = HINTS.get(hk, ([], [])) if hk else ([], [])
        own = ctx_music_tags((ctx or {}).get("tags")) + list(extra_tags or [])
        # свои метки (music_context, mood) действуют всегда; подсказки по умолчанию — пока данных мало
        self.hint_name = hk
        # 1.6.3: свои метки (контекст Хизер и mood) отдельно — только они и лайки дают жилы радио
        self.own = list(dict.fromkeys(own))
        self.prefer = list(dict.fromkeys(own + ([] if self.enough else prefer)))
        self.avoid = [] if self.enough else list(avoid)

    def artist(self, key: str) -> float:
        if not key:
            return 0.0
        s = self.artists.get(key, 0.0)
        if self.enough:
            s += CTX_BOOST * self.ctx_artists.get(key, 0.0)
        at = self.artist_tags.get(key, set())
        s += HINT_BONUS * min(2, len(at & set(self.prefer)))
        if at & set(self.avoid):
            s -= AVOID_PENALTY
        return s

    def tag(self, word: str) -> float:
        s = self.tags.get(word, 0.0)
        if self.enough:
            s += CTX_BOOST * self.ctx_tags.get(word, 0.0)
        if word in self.prefer:
            s += HINT_BONUS * 2
        if word in self.avoid:
            s -= AVOID_PENALTY * 2
        return s

    def track(self, entry: dict) -> float:
        weights = [self.track_weights[k] for k in radio._entry_keys(entry) if k in self.track_weights]
        return max(-4, min(4, max(weights, key=abs, default=0)))

    def radio_artist(self, key: str) -> float:
        return self.radio_ratings.get(("artist", key), 0.0)

    def radio_avoided_genre(self, entry: dict) -> str | None:
        tags, _ = _record_features(entry, self.recordings)
        matched = {GENRE_ALIASES.get(tag) for tag in tags} & self.avoided_genres
        return min(matched) if matched and not (radio._play_keys(entry) & self.exact_likes) else None

    def radio_track(self, entry: dict) -> float:
        return max((self.radio_ratings.get(("track", key), 0.0) for key in radio._play_keys(entry)),
                   key=lambda value: (abs(value), -value), default=0.0)

    def radio_familiar(self, entry: dict) -> bool:
        return (bool(radio._play_keys(entry) & self.exact_likes) or self.radio_track(entry) >= 0.7
                or self.radio_artist(radio.artist_key(entry.get("artist"))) >= 1.0)

    def radio_rejected(self, entry: dict) -> bool:
        if radio._play_keys(entry) & self.exact_likes:
            return False
        if self.radio_track(entry) <= -1.75 or self.radio_artist(radio.artist_key(entry.get("artist"))) <= -3:
            return True
        return (not self.radio_familiar(entry) and
                (entry.get("catalog_pool") in self.poor_pools or self.radio_feedback(entry) <= -2.5))

    def radio_feedback(self, entry: dict) -> float:
        tags, _ = _record_features(entry, self.recordings)
        tags.update(GENRE_ALIASES[tag] for tag in list(tags) if tag in GENRE_ALIASES)
        specific = [self.radio_ratings.get(("tag", tag), 0.0) for tag in tags - GENERIC_TAGS]
        # Близкие жанры часто описывают одну запись. Учитываем сильнейший сигнал каждого знака.
        genre = max([0.0, *specific]) + min([0.0, *specific])
        track = self.radio_track(entry)
        artist = self.radio_artist(radio.artist_key(entry.get("artist")))
        origin = self.radio_ratings.get(("pool", entry.get("catalog_pool")), 0.0)
        pool = max(-3.0, min(3.0, origin))
        unknown_penalty = 1.25 if not tags and origin < -5 else 0.0
        seed = max(-3.0, min(3.0, self.radio_artist(entry.get("seed_artist")) * 0.40))
        return artist + track + 0.75 * genre + 0.55 * pool + seed - unknown_penalty

    def radio_score(self, entry: dict) -> float:
        tags = set(radio.tag_words(entry.get("feature_tags") or entry.get("tags")))
        context = min(2, len(tags & set(self.prefer))) - min(2, len(tags & set(self.avoid)))
        return self.radio_feedback(entry) + context

    def explore_tags(self, base: list[str]) -> list[str]:
        """Метки для запросов «исследования»: свои и подсказки первыми, затем по весу.
        Метки с отрицательным весом не ищем."""
        pool = list(dict.fromkeys(self.prefer + list(base) +
                                  [t for t, w in sorted(self.tags.items(), key=lambda p: -p[1]) if w > 0]))
        pool = [t for t in pool if t not in self.avoid and self.tag(t) >= 0]
        return sorted(pool, key=lambda t: -self.tag(t))

    def order_tags(self, tags: list[str]) -> list[str]:
        return sorted(tags, key=lambda t: -self.tag(t))


def shifts(taste: dict, n: int = 6) -> list[str]:
    """Последние реакции с базовой оценкой радио до поправок на контекст и связи."""
    names = {"like": "лайк", "dislike": "не зашло", "finish": "дослушана", "skip": "переключение"}
    out = []
    for s in reversed(signals(taste)[-n:]):
        who = s["name"] or ", ".join(s["tags"][:2]) or "?"
        when = time.strftime("%d.%m %H:%M", time.localtime(s["t"]))
        fraction = listened_fraction(s["entry"])
        portion = f", {fraction:.0%}" if fraction is not None else ""
        out.append(f"{when} {names[s['kind']]} — {who} {radio_vote(s):+.1f}{portion} ({describe(s['ctx'])})")
    return out
