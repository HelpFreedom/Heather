"""Необязательный поставщик субтитров для фоновых исследований."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import gather
from core import MODULE_DIR

SOURCE_DIR = MODULE_DIR.parent / "youtube-study"
REGISTRY = MODULE_DIR.parent.parent / "state" / "modules.json"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
VIDEO_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
VIDEO_BUDGET = 45
ROUTED_BUDGET = 65
SEARCH_TIMEOUT = 11
READ_TIMEOUT = 14
MAX_CAPTION_ATTEMPTS = 6


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def is_video_site(host: str) -> bool:
    return host in VIDEO_HOSTS or host.endswith(".youtube.com")


def url_key(url: str) -> str:
    """Канонический URL видео, общий для всех его таймкодов и коротких ссылок."""
    try:
        p = urlsplit(url)
    except ValueError:
        return ""
    if p.scheme != "https" or p.netloc.lower() not in VIDEO_HOSTS:
        return ""
    if p.hostname == "youtu.be":
        video_id = p.path.removeprefix("/")
    elif p.path == "/watch":
        video_id = parse_qs(p.query).get("v", [""])[0]
    else:
        return ""
    return watch_url(video_id) if VIDEO_ID.fullmatch(video_id) else ""


def quote_at(url: str, transcript: str) -> str:
    """Таймкод в ссылке должен совпасть с началом цитируемой реплики."""
    values = parse_qs(urlsplit(url).query).get("t", [])
    if not values:
        return transcript
    value = values[0].removesuffix("s")
    if not re.fullmatch(r"\d{1,6}", value):
        return ""
    for row in transcript.splitlines():
        stamp = re.match(r"^\[((?:\d+:)?\d\d:\d\d)\] ", row)
        if stamp:
            seconds = 0
            for part in stamp[1].split(":"):
                seconds = seconds * 60 + int(part)
            if seconds == int(value):
                return row
    return ""


def policy() -> tuple[int | None, str]:
    try:
        registered = json.loads(REGISTRY.read_text("utf-8")).get("youtube-study")
        if registered is None:
            return None, "disabled"
        if registered.get("enabled") is not True:
            return None, "disabled"
        cfg = json.loads((SOURCE_DIR / "config.json").read_text("utf-8"))
        if cfg.get("enabled") is not True:
            return None, "disabled"
        value = cfg.get("priority_bonus_pct", 5)
        return (value if type(value) is int and 0 <= value <= 20 else 5), ""
    except (OSError, ValueError, TypeError, AttributeError):
        return None, "unavailable"


def settings() -> int | None:
    return policy()[0]


def call(request: dict, timeout: float) -> dict:
    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(SOURCE_DIR / "source.py")], input=json.dumps(request),
            text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"}, timeout=timeout, check=True)
        result = json.loads(proc.stdout)
        return result if isinstance(result, dict) else {"error": "BadOutput"}
    except subprocess.TimeoutExpired:
        return {"error": "TimeoutExpired"}
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return {"error": type(e).__name__}


def candidates(query: str, bonus: int) -> list[dict]:
    if not gather.stems(query):
        return []
    data = call({"op": "search", "query": query}, SEARCH_TIMEOUT)
    items = data.get("items")
    rows = _matches(query, query, bonus, items) if isinstance(items, list) else []
    return [{**row[3], "rank": i} for i, row in enumerate(rows)]


def _matches(query: str, topic: str, bonus: int, items: list) -> list[tuple]:
    terms = gather.stems(query)
    if not terms:
        return []
    result = []
    seen = set()
    scope = set(re.findall(r"\b(?:19\d{2}|20\d{2}|\d+\.\d+(?:\.\d+)?)\b", topic))
    for position, item in enumerate(items[:5]):
        if not isinstance(item, dict):
            continue
        video_id = item.get("id", "")
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or video_id in seen:
            continue
        title = str(item.get("title") or "")[:220]
        description = str(item.get("description") or "")[:400]
        text = f"{title} {description}".casefold().replace("ё", "е")
        hits = sum(t in text for t in terms)
        if hits < min(2, len(terms)):
            continue
        seen.add(video_id)
        scope_hits = sum(bool(re.search(rf"(?<![\d.]){re.escape(s)}(?!\d|\.\d)", text)) for s in scope)
        result.append((scope_hits, hits, position,
                       {"url": watch_url(video_id), "title": title, "snippet": description,
                        "video_id": video_id, "priority_bonus_pct": bonus,
                        "hits": 1, "via": "youtube-study"}))
    result.sort(key=lambda r: (-r[0], -r[1], r[2]))
    return result


def diagnostics(status: str) -> dict:
    return {"status": status, "queries_attempted": 0, "items": 0, "eligible": 0,
            "caption_attempts": 0, "read": 0, "cited": 0, "search_errors": 0, "search_timeouts": 0,
            "caption_errors": 0, "caption_timeouts": 0, "no_transcript": 0, "budget_limited": False}


def _outcome(stats: dict) -> str:
    if stats["read"]:
        return "ok"
    if stats["caption_timeouts"] or (stats["search_timeouts"] and not stats["caption_attempts"]):
        return "timeout"
    if stats["no_transcript"]:
        return "no_transcript"
    if stats["caption_errors"] or (stats["search_errors"] and not stats["items"]):
        return "unavailable"
    if stats["budget_limited"]:
        return "budget"
    return "filtered" if stats["items"] else "no_results"


def collect(topic: str, queries: list[str], bonus: int, deadline: float, limit: int,
            still_wanted, clock=time.monotonic) -> tuple[list[dict], list[dict], dict]:
    """Прочитать до limit подходящих роликов в пределах общего срока для YouTube."""
    stats = diagnostics("budget")
    found = {}
    for query in queries:
        if deadline - clock() < SEARCH_TIMEOUT + READ_TIMEOUT:
            stats["budget_limited"] = True
            break
        still_wanted()
        stats["queries_attempted"] += 1
        data = call({"op": "search", "query": query}, SEARCH_TIMEOUT)
        items = data.get("items")
        if not isinstance(items, list):
            key = "search_timeouts" if data.get("error") == "TimeoutExpired" else "search_errors"
            stats[key] += 1
            continue
        stats["items"] += len(items)
        for scope, hits, position, row in _matches(query, topic, bonus, items):
            key = row["video_id"]
            score = (scope, hits, -position)
            previous = found.get(key)
            if previous is not None:
                row["hits"] += previous[1]["hits"]
                if score < previous[0]:
                    score, row = previous[0], {**previous[1], "hits": row["hits"]}
            found[key] = (score, row)
    ordered = sorted(found.values(), key=lambda pair: pair[0], reverse=True)
    clips = [{**row, "rank": i} for i, (_, row) in enumerate(ordered)]
    stats["eligible"] = len(clips)
    terms = gather.stems(topic + " " + " ".join(queries))
    pages = []
    for candidate in clips[:MAX_CAPTION_ATTEMPTS]:
        if stats["read"] >= limit:
            break
        if deadline - clock() < READ_TIMEOUT:
            stats["budget_limited"] = True
            break
        still_wanted()
        stats["caption_attempts"] += 1
        page = read(candidate, terms)
        pages.append(page)
        if page["ok"]:
            stats["read"] += 1
        else:
            reason = page.get("video_status")
            key = {"timeout": "caption_timeouts", "unavailable": "caption_errors"}
            stats[key.get(reason, "no_transcript")] += 1
    stats["status"] = _outcome(stats)
    return clips, pages, stats


def read(candidate: dict, terms: list[str]) -> dict:
    data = call({"op": "captions", "id": candidate["video_id"], "terms": terms}, READ_TIMEOUT)
    url = candidate["url"]
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        if data.get("error") == "TimeoutExpired":
            status, reason = "timeout", "истекло время получения субтитров"
        elif data.get("error"):
            status, reason = "unavailable", "сбой получения субтитров"
        else:
            status, reason = "no_transcript", "субтитры недоступны"
        return {"ok": False, "url": url, "error": reason, "video_status": status}
    caption_type = "автоматические" if data.get("automatic") is not False else "авторские"
    date = str(data.get("date") or "")[:10]
    fields = (str(data.get("channel") or "")[:120],
              f"дата загрузки {date}" if date else "дата загрузки неизвестна",
              f"{caption_type}, {str(data.get('language') or '')[:12]}")
    title = str(data.get("title") or candidate["title"])[:220] + " — " + " · ".join(x for x in fields if x)
    return {"ok": True, "url": url, "title": title, "text": text[:7500], "video": True,
            "upload_date": date}
