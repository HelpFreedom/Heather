"""Каталог записей и поиск похожих треков через публичные API."""

import json
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import radio

MUSICBRAINZ = "https://musicbrainz.org/ws/2/"
LISTENBRAINZ = "https://api.listenbrainz.org/1/"
LABS = "https://labs.api.listenbrainz.org/similar-recordings/json"
LABS_ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
SOUNDALIKE = "https://soundalike.yassin.app/api/anysong/similar"
DEEZER = "https://api.deezer.com/"
DEEZER_TRACK = DEEZER + "track/"
DEEZER_ID = re.compile(r"deezer:([1-9]\d*)")
MBID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
POOL_SIZE = 32
VERSION_WORDS = re.compile(r"\b(instrumental|karaoke|live|remix|cover|acoustic|demo|sped up|slowed)\b", re.I)
VERSION_TRANSLATIONS = {
    "live": r"концерт\w*|живое\s+выступление",
    "cover": r"кавер\w*",
    "remix": r"ремикс\w*",
    "demo": r"демо\w*",
    "acoustic": r"акустическ\w*|акустика",
    "instrumental": r"инструментал\w*",
    "karaoke": r"караоке",
}
EDITION_WORDS = re.compile(r"\b(?:re-?record(?:ed|ing)|extended\s+(?:version|mix)|radio\s+edit|remaster(?:ed)?"
                           r"|перезапись|ремастер\w*|расширенн\w*\s+версия|альтернативн\w*\s+версия)\b", re.I)
SOUNDTRACK_SOURCE = re.compile(r"\b(?:ost|soundtrack|саундтрек\w*|music\s*[&+]\s*ambience"
                               r"|(?:theme|тема)\s+(?:from|из))\b", re.I)
ORIGINAL_SOUNDTRACK = re.compile(r"\boriginal(?:\s+(?:game|video|motion|picture|television|film))*\s+soundtrack\b"
                                 r"|\bоригинальн\w*\s+саундтрек\b", re.I)
VIDEO_SUFFIX = re.compile(r"\s*[(\[]\s*(?:official\s+(?:music\s+)?(?:video|audio|visuali[sz]er)"
                          r"|(?:4k|hd)(?:\s+video)?)\s*[)\]]\s*$", re.I)
SIMILARITY_PROVIDERS = {"labs": "ListenBrainz Labs", "soundalike": "Soundalike"}


def request(url: str, params: dict) -> dict | list:
    req = Request(url + ("?" + urlencode(params, doseq=True) if params else ""), headers={
        "Accept": "application/json",
        "User-Agent": "HeatherMusic/1.11.0 (https://github.com/HelpFreedom)",
    })
    with urlopen(req, timeout=12 if url == SOUNDALIKE else 5) as response:
        data = response.read(512 * 1024 + 1)
    if len(data) > 512 * 1024:
        raise ValueError("Ответ каталога слишком велик")
    return json.loads(data)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _mbid(value) -> str:
    return value.lower() if isinstance(value, str) and MBID.fullmatch(value) else ""


def _text(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _lucene(value: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", value)


def _title(artist: str, title: str) -> str:
    left = radio.title_artist(title)
    if left and radio.artist_key(left) == radio.artist_key(artist):
        title = radio.TITLE_SEP_RE.split(title, maxsplit=1)[1]
    return VIDEO_SUFFIX.sub("", title).strip()


def _versions(title: str) -> set[str]:
    return {word.casefold() for word in VERSION_WORDS.findall(title)}


def _same_title(artist: str, first: str, second: str) -> bool:
    return recording_key(artist, first) == recording_key(artist, second)


def recording_key(artist: str, title: str) -> tuple:
    return radio._track_key(title, artist), frozenset(_versions(_title(artist, title)))


def _recording_search(get, artist: str, title: str) -> list[dict]:
    query_title = radio.BRACKETS_RE.sub(" ", title).strip() or title
    found = _dict(get(MUSICBRAINZ + "recording", {
        "query": f'recording:"{_lucene(query_title)}" AND artist:"{_lucene(artist)}"',
        "fmt": "json", "limit": 10,
    }))
    return _rows(found.get("recordings"))


def similar_artist_recordings(get, artist: str, title: str) -> list[dict]:
    """Найти артиста по конкретному лайку, затем взять записи из его музыкального окружения."""
    title = _title(artist, title)
    found = _recording_search(get, artist, title)
    wanted = radio._track_key(title, artist)
    key = radio.artist_key(artist)
    artist_ids = set()
    for row in found:
        if radio._track_key(row.get("title"), artist) != wanted:
            continue
        for credit in _rows(row.get("artist-credit")):
            details = _dict(credit.get("artist"))
            if key in {radio.artist_key(details.get("name")), radio.artist_key(credit.get("name"))}:
                if mid := _mbid(details.get("id")):
                    artist_ids.add(mid)
    if len(artist_ids) != 1:
        return []
    artist_id, = artist_ids
    groups = _dict(get(LISTENBRAINZ + f"lb-radio/artist/{artist_id}", {
        "mode": "medium", "max_similar_artists": 10, "max_recordings_per_artist": 4,
        "pop_begin": 0, "pop_end": 100,
    }))
    # Берём по одной записи из каждого списка, прежде чем взять вторую у того же артиста.
    rows = [_rows(group)[:4] for group in groups.values()]
    ids = [group[i].get("recording_mbid") for i in range(4) for group in rows if i < len(group)]
    return recording_metadata(get, ids)


def tagged_recordings(get, tags: tuple[str, ...]) -> list[dict]:
    result = get(LISTENBRAINZ + "lb-radio/tags", {
        "tag": tags, "operator": "AND", "pop_begin": 0, "pop_end": 100, "count": POOL_SIZE,
    })
    ids = [row.get("recording_mbid") if isinstance(row, dict) else row
           for row in result] if isinstance(result, list) else []
    return recording_metadata(get, ids)


def recording_metadata(get, ids: list) -> list[dict]:
    ids = list(dict.fromkeys(mid for value in ids if (mid := _mbid(value))))[:POOL_SIZE]
    if not ids:
        return []
    data = _dict(get(LISTENBRAINZ + "metadata/recording/", {
        "recording_mbids": ",".join(ids), "inc": "artist tag",
    }))
    out = []
    for mid in ids:
        row = _dict(data.get(mid))
        recording = _dict(row.get("recording"))
        artist = _text(_dict(row.get("artist")).get("name"), 100)
        title = _text(recording.get("name"), 150)
        length = recording.get("length")
        duration = length / 1000 if isinstance(length, (int, float)) else None
        if not artist or not title or not radio.single_track(title, duration):
            continue
        if any("vocal" in str(rel.get("type", "")).casefold() for rel in _rows(recording.get("rels"))):
            continue
        tags = _dict(row.get("tag"))
        names = [t.get("tag") for t in _rows(tags.get("recording")) + _rows(tags.get("artist"))]
        out.append({"artist": artist, "title": title, "duration": duration,
                    "recording_mbid": mid, "tags": list(dict.fromkeys(radio.tag_words(names)))[:5]})
    return out


def similar_recordings(get, seed: dict) -> list[dict]:
    """Записи, которые слушают рядом с выбранным треком, по данным ListenBrainz Labs."""
    mid = _mbid(seed.get("recording_mbid"))
    if not mid:
        artist = seed["artist"]
        title = _title(artist, seed["title"])
        key = radio.artist_key(artist)
        matches = []
        for row in _recording_search(get, artist, title):
            length = row.get("length")
            duration = length / 1000 if isinstance(length, (int, float)) else None
            artists = {radio.artist_key(credit.get("name") or _dict(credit.get("artist")).get("name"))
                       for credit in _rows(row.get("artist-credit"))}
            if (not row.get("video") and key in artists and _mbid(row.get("id"))
                    and _same_title(artist, title, _text(row.get("title"), 200))
                    and radio.single_track(row.get("title"), duration)):
                matches.append((duration, _mbid(row["id"])))
        if radio.duration_ok(seed.get("duration")):
            length = float(seed["duration"])
            matches = sorted((m for m in matches if abs(m[0] - length) <= 15), key=lambda m: abs(m[0] - length))
        elif matches and max(m[0] for m in matches) - min(m[0] for m in matches) > 15:
            return []
        if not matches:
            return []
        mid = matches[0][1]
    result = get(LABS, {"recording_mbids": mid, "algorithm": LABS_ALGORITHM})
    ids = [row.get("recording_mbid") for row in _rows(result) if _mbid(row.get("reference_mbid")) == mid
           and _mbid(row.get("recording_mbid")) != mid]
    return recording_metadata(get, ids)


def soundalike_recordings(get, seed: dict) -> list[dict]:
    """Похожие по звучанию записи с независимой проверкой метаданных по ID каталога."""
    artist = seed["artist"]
    title = _title(artist, seed["title"])
    response = _dict(get(SOUNDALIKE, {"artist": artist, "title": title}))
    query = _dict(response.get("query"))
    if (response.get("ok") is not True or radio.artist_key(query.get("artist")) != radio.artist_key(artist)
            or not _same_title(artist, title, _text(query.get("title"), 150))):
        return []
    rows = _rows(_dict(response.get("results")).get("vibe"))
    out, seen = [], set()
    for row in rows[:10]:
        rid = row.get("id")
        name, song = _text(row.get("artist"), 100), _text(row.get("title"), 150)
        if (type(rid) is not int or rid <= 0 or rid in seen or rid == query.get("id") or not name or not song
                or not radio.single_title(song)
                or (radio.artist_key(name) == radio.artist_key(artist) and _same_title(artist, title, song))):
            continue
        seen.add(rid)
        try:
            details = _dict(get(f"{DEEZER_TRACK}{rid}", {}))
        except OSError:
            if out:
                break
            raise
        actual_artist = _text(_dict(details.get("artist")).get("name"), 100)
        actual_title = _text(details.get("title"), 150)
        version = _text(details.get("title_version"), 80)
        if version and version.casefold() not in actual_title.casefold():
            actual_title = f"{actual_title} {version}" if version.startswith("(") else f"{actual_title} ({version})"
        duration = details.get("duration")
        if (details.get("id") != rid or radio.artist_key(actual_artist) != radio.artist_key(name)
                or not _same_title(name, song, actual_title) or not radio.single_track(actual_title, duration)):
            continue
        out.append({"artist": actual_artist, "title": actual_title, "duration": duration,
                    "catalog_id": f"deezer:{rid}", "tags": []})
    return out


def artist_recordings(get, seed: dict, *, artist_id: int | None = None, offset: int = 0,
                      albums: bool = False) -> tuple[list[dict], int | None, int | None]:
    """Страница из каталога исполнителя, подтверждённого по конкретной записи."""
    artist, title = seed["artist"], seed["title"]
    key = radio.artist_key(artist)

    def response(path: str, params: dict) -> dict:
        data = _dict(get(DEEZER + path, params))
        if data.get("error"):
            raise ValueError("каталог Deezer вернул ошибку")
        return data

    if artist_id is None:
        match = DEEZER_ID.fullmatch(str(seed.get("catalog_id") or ""))
        if match:
            row = response(f"track/{match[1]}", {})
            rows = [row] if row.get("id") == int(match[1]) else []
        else:
            song = radio.BRACKETS_RE.sub(" ", _title(artist, title))
            query = " ".join(re.findall(r"[^\W_]+", f"{artist} {song}"))
            rows = _rows(response("search/track", {"q": query, "limit": 12}).get("data"))
        ids = set()
        duration = seed.get("duration")
        for row in rows:
            credit = _dict(row.get("artist"))
            aid = credit.get("id")
            if (type(aid) is not int or aid <= 0 or radio.artist_key(credit.get("name")) != key
                    or not _same_title(artist, title, _text(row.get("title"), 200))):
                continue
            if (radio.duration_ok(duration) and radio.duration_ok(row.get("duration"))
                    and abs(float(duration) - float(row["duration"])) > 15):
                continue
            ids.add(aid)
        if len(ids) != 1:
            return [], None, None
        artist_id, = ids

    resource = "albums" if albums else "top"
    page = response(f"artist/{artist_id}/{resource}", {"limit": 1 if albums else 50, "index": offset})
    items = _rows(page.get("data"))
    end = offset + len(items)
    total = page.get("total")
    next_offset = end if items and type(total) is int and end < total else None
    rows = items
    if albums:
        rows = []
        if items:
            album = items[0]
            album_id = album.get("id")
            if (type(album_id) is int and album_id > 0 and not re.search(
                    r"\b(?:remix(?:es)?|karaoke|demos?|tribute|live)\b", str(album.get("title") or ""), re.I)):
                rows = _rows(response(f"album/{album_id}/tracks", {"limit": 100}).get("data"))
    out = []
    seed_versions = _versions(_title(artist, title))
    for row in rows:
        credit = _dict(row.get("artist"))
        rid, duration = row.get("id"), row.get("duration")
        song = _text(row.get("title"), 180)
        version = _text(row.get("title_version"), 80)
        if _versions(" ".join([version, *radio.BRACKETS_RE.findall(song)])) - seed_versions:
            continue
        if version and version.casefold() not in song.casefold():
            song = f"{song} {version}" if version.startswith("(") else f"{song} ({version})"
        if (credit.get("id") == artist_id and radio.artist_key(credit.get("name")) == key
                and type(rid) is int and rid > 0 and song and radio.single_track(song, duration)):
            out.append({"artist": artist, "title": song, "duration": duration, "catalog_id": f"deezer:{rid}", "tags": []})
    return out, artist_id, next_offset


def related_artists(get, artist_id: int) -> dict[int, str]:
    data = _dict(get(DEEZER + f"artist/{artist_id}/related", {"limit": 20}))
    if data.get("error"):
        raise ValueError("каталог Deezer вернул ошибку")
    return {row["id"]: _text(row.get("name"), 100) for row in _rows(data.get("data"))[:20]
            if type(row.get("id")) is int and row["id"] > 0 and _text(row.get("name"), 100)}


def title_contains(title: str, phrase: str) -> bool:
    words = " ".join(re.findall(r"[^\W_]+", phrase.casefold()))
    text = " ".join(re.findall(r"[^\W_]+", title.casefold()))
    return bool(words) and f" {words} " in f" {text} "


def soundtrack_recordings(get, project: str, references: list[str]) -> list[dict]:
    """Найти оригинальное издание и подтвердить его хотя бы одним знакомым названием."""
    rows = _dict(get(DEEZER + "search/album", {"q": project, "limit": 12}))
    if rows.get("error"):
        raise ValueError("каталог Deezer вернул ошибку")
    albums = [(row["id"], row["title"]) for row in _rows(rows.get("data"))
              if type(row.get("id")) is int and row["id"] > 0 and isinstance(row.get("title"), str)
              and ORIGINAL_SOUNDTRACK.search(row["title"]) and title_contains(row["title"], project)
              and studio_upload(_title(project, row["title"]))]
    for aid, name in albums[:2]:
        album = _dict(get(DEEZER + f"album/{aid}", {}))
        if album.get("error"):
            raise ValueError("каталог Deezer вернул ошибку")
        if album.get("id") != aid or album.get("title") != name or album.get("record_type") != "album":
            continue
        tracks = _rows(_dict(album.get("tracks")).get("data"))
        count = album.get("nb_tracks")
        if type(count) is int and count > len(tracks):
            page = _dict(get(DEEZER + f"album/{aid}/tracks", {"limit": 100}))
            if page.get("error"):
                raise ValueError("каталог Deezer вернул ошибку")
            tracks = _rows(page.get("data")) or tracks
        mentioned = {_text(row.get("title"), 180) for row in tracks
                     if any(title_contains(ref, _text(row.get("title"), 180)) for ref in references)}
        if not any(len(radio.artist_key(title)) >= 6 for title in mentioned):
            continue
        out = []
        for row in tracks[:100]:
            artist = _text(_dict(row.get("artist")).get("name"), 100)
            title = _text(row.get("title"), 180)
            tid, duration = row.get("id"), row.get("duration")
            if (type(tid) is int and tid > 0 and artist and title and title not in mentioned
                    and radio.single_track(title, duration) and studio_upload(title)
                    and not _edition_hints(_text(row.get("title_version"), 80))):
                out.append({"artist": artist, "title": title, "duration": duration,
                            "catalog_id": f"deezer:{tid}", "tags": ["soundtrack"]})
        if out:
            return out
    return []


def media_matches(recording: dict, candidate: dict) -> bool:
    """Проверить версию записи в выдаче перед загрузкой и после неё."""
    title = candidate.get("found") or candidate.get("title")
    artist = recording["artist"]
    artist_key = radio.artist_key(artist)
    return (bool(artist_key) and _media_duration_matches(recording, title, candidate.get("duration"))
            and radio.artist_matches(candidate, artist_key) and _same_title(artist, title, recording["title"])
            and not (_version_hints(_title(artist, title)) - _version_hints(_title(artist, recording["title"]))))


def _media_duration_matches(recording: dict, title, duration) -> bool:
    expected = recording.get("title")
    if (not isinstance(title, str) or not title or not isinstance(expected, str) or not expected
            or not radio.single_track(expected, recording.get("duration"))
            or not radio.single_track(title, duration)):
        return False
    tolerance = 20.0
    if recording.get("catalog_id") or str(recording.get("catalog_pool") or "").startswith("labs:"):
        tolerance = min(12.0, max(5.0, float(recording["duration"]) * 0.06))
    return abs(float(duration) - float(recording["duration"])) <= tolerance


def _version_hints(title: str) -> set[str]:
    return _versions(title) | {kind for kind, terms in VERSION_TRANSLATIONS.items()
                               if re.search(rf"\b(?:{terms})\b", title, re.I)}


def studio_upload(title: str) -> bool:
    return bool(title) and not _version_hints(title)


def _edition_hints(title: str) -> set[str]:
    return _version_hints(title) | {word.casefold() for word in EDITION_WORDS.findall(title)}


def _fold(value) -> str:
    return radio.rotation_key(radio.artist_key(value)) if isinstance(value, str) else ""


def plausible_media(recording: dict, result: dict) -> bool:
    """Оставить для разбора выдачу с сопоставимой длительностью и признаком нужной записи."""
    title = result.get("title")
    if not _media_duration_matches(recording, title, result.get("duration")):
        return False
    artist = recording["artist"]
    if _edition_hints(_title(artist, title)) - _edition_hints(_title(artist, recording["title"])):
        return False
    key = _fold(artist)
    song = _fold(_title(artist, recording["title"]))
    return (bool(key) and key in {_fold(result.get("artist_meta")), _fold(result.get("artist")),
                                  _fold(radio.title_artist(title)),
                                  _fold(radio.channel_info(result.get("channel"))[0])}
            or len(song) >= 4 and song in _fold(title))


def verified_media_matches(recording: dict, media: dict) -> bool:
    """Сверить полные музыкальные метаданные источника с записью каталога."""
    title = media.get("found")
    if not _media_duration_matches(recording, title, media.get("duration")):
        return False
    credit, song = media.get("media_credit"), media.get("media_track")
    artist, expected = recording["artist"], recording["title"]
    if not _fold(credit) or _fold(credit) != _fold(artist) or not isinstance(song, str) or not song:
        return False
    expected = _title(artist, expected)
    song = _title(credit, song)
    expected_editions = _edition_hints(expected)
    return (_fold(song) == _fold(expected) and _edition_hints(song) == expected_editions
            and not (_edition_hints(_title(credit, title)) - expected_editions))
