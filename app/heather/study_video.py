"""A bounded, independent YouTube source for Study."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import time
from contextlib import suppress
from datetime import date

from . import config, modules, recall

MODULE = "youtube-study"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
SCOPE = re.compile(r"(?<![\w.])v?(20\d{2}|\d+(?:\.\d+)+)(?!\w|\.\d)", re.I)
PRIVATE_QUERY = re.compile(
    r"https?://|\S+@\S+|\d{7,}|\+\d[\d\s\-()]{8,}\d|"
    r"(?<!\d)(?:\+?7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)|"
    r"\b(?:парол\w*|токен\w*|договор\w*|номер\w*\s+(?:\w+\s+)?сч[её]т|"
    r"ключ(?:а|у|ом|е|и|ей|ам|ами|ах)?|password|passwd|token|api[\s_-]?key|secret)\b", re.I)
MAX_EXCERPT = 1800
MAX_RESPONSE = 64_000
SEARCH_TIMEOUT = 11
CAPTIONS_TIMEOUT = 14
TOTAL_TIMEOUT = 55


def public_query(value, limit: int = 240) -> str:
    """Only a short public search phrase can leave Study via this adapter."""
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) in (127, 0x202E) for char in value):
        return ""
    query = " ".join(value.split())
    return query if 0 < len(query) <= limit and not PRIVATE_QUERY.search(query) else ""


def compact_query(value) -> str:
    query = public_query(value, 2048)
    if not query:
        return ""
    filler = recall.STOP | {"какие", "какой", "данные", "нужны", "открытые", "публичные",
                           "проверки", "исследования", "проверить", "сравнить", "способ", "по", "на", "в"}
    terms = [word.strip('«»",.:;?!()') for word in query.split()]
    key = [word for word in terms if word and word.casefold() not in filler]
    selected = key if len(key) <= 9 else key[:6] + key[-3:]
    return public_query(" ".join(selected), 120)


def available() -> bool:
    try:
        row = modules.load_state().get(MODULE, {})
        folder = config.MODULES / MODULE
        return (row.get("enabled") is True and (folder / "source.py").is_file()
                and json.loads((folder / "config.json").read_text("utf-8")).get("enabled") is True)
    except (OSError, ValueError, AttributeError):
        return False


async def _rpc(request: dict, timeout: float) -> dict:
    path = config.MODULES / MODULE / "source.py"
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(path), cwd=path.parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"}, limit=MAX_RESPONSE)
    except OSError:
        return {"error": "unavailable"}
    try:
        async with asyncio.timeout(timeout):
            proc.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            await proc.stdin.drain()
            proc.stdin.close()
            response = await proc.stdout.readline()
            if await proc.wait() != 0:
                return {"error": "unavailable"}
            data = json.loads(response)
        return data if isinstance(data, dict) else {"error": "unavailable"}
    except TimeoutError:
        return {"error": "timeout"}
    except (OSError, ValueError):
        return {"error": "unavailable"}
    finally:
        if proc.returncode is None:
            # The provider can have yt-dlp running in the same process group.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            # communicate drains the pipe even if readline exceeded its limit.
            await proc.communicate()


def _line(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _match(value: str, terms: list[str]) -> int:
    text = value.casefold().replace("ё", "е")
    words = re.findall(r"[\w-]+", text)
    return sum(any(word.startswith(term) for word in words) for term in terms)


def _excerpt(text: str, terms: list[str]) -> str:
    """Keep a verbatim, contiguous window near the relevant subtitles."""
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    if not rows:
        return ""
    index = max(range(len(rows)), key=lambda i: _match(rows[i], terms))
    if len(rows[index]) >= MAX_EXCERPT:
        return rows[index][:MAX_EXCERPT]
    first = index - 1 if index and len(rows[index - 1]) + len(rows[index]) < MAX_EXCERPT else index
    selected = ""
    for row in rows[first:]:
        if len(selected) + len(row) + 1 > MAX_EXCERPT:
            break
        selected = f"{selected}\n{row}" if selected else row
    return selected


def _date(value) -> str:
    try:
        parsed = date.fromisoformat(value)
        return value if value == parsed.isoformat() else ""
    except (ValueError, TypeError):
        return ""


async def collect(question: str, queries: list[str]) -> dict:
    """Return inspected captions in Study's research-result shape."""
    start = time.monotonic()
    stats = {"status": "disabled", "queries_attempted": 0, "search_responses": 0, "items": 0, "eligible": 0,
             "caption_attempts": 0, "read": 0}
    excerpts, videos, lines = [], [], []

    def result(status: str) -> dict:
        stats["status"] = status
        return {"status": "done", "source_route": "video_first", "video_diagnostics": stats,
                "elapsed_sec": round(time.monotonic() - start, 2), "links_alive": len(excerpts),
                "confidence": "средняя" if excerpts else "нет данных",
                "brief": "\n".join(lines), "source_excerpts": excerpts, "video_sources": videos}

    if not available():
        return result("disabled")
    public_question = public_query(question, 2048)
    if not public_question:
        return result("filtered")
    alternatives = [query for raw in queries[:2] if (query := public_query(raw, 120))]
    compact = compact_query(public_question)
    original = public_query(public_question)
    options = (*alternatives, compact, original) if alternatives else (original, compact)
    phrases = list(dict.fromkeys(q for q in options if q and recall.stems(q)))[:3]
    if not phrases:
        return result("no_query")
    question_scope = set(SCOPE.findall(public_question))
    candidates = {}
    issues = set()
    for query in phrases:
        if candidates and query not in alternatives:
            break
        if not available():
            issues.add("disabled")
            break
        remaining = TOTAL_TIMEOUT - (time.monotonic() - start)
        if remaining < 1:
            issues.add("budget")
            break
        terms = recall.stems(query)
        stats["queries_attempted"] += 1
        response = await _rpc({"op": "search", "query": query}, min(SEARCH_TIMEOUT, remaining))
        items = response.get("items")
        if not isinstance(items, list) or response.get("error"):
            issues.add("timeout" if response.get("error") in ("timeout", "TimeoutExpired") else "unavailable")
            continue
        stats["search_responses"] += 1
        stats["items"] += len(items[:5])
        for position, item in enumerate(items[:5]):
            if not isinstance(item, dict):
                continue
            video_id = item.get("id")
            if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
                continue
            title = _line(item.get("title"), 220)
            summary = title + " " + _line(item.get("description"), 400)
            hits = _match(summary, terms)
            if hits < min(2, len(terms)):
                continue
            scope = len(question_scope.intersection(SCOPE.findall(summary)))
            rank = (scope, hits / len(terms), hits, -position)
            if video_id not in candidates or rank > candidates[video_id][0]:
                candidates[video_id] = (rank, title, terms)
    stats["eligible"] = len(candidates)
    caption_terms = recall.stems(" ".join((public_question, *phrases)), limit=12)
    for video_id in sorted(candidates, key=lambda key: candidates[key][0], reverse=True)[:3]:
        remaining = TOTAL_TIMEOUT - (time.monotonic() - start)
        if remaining < 1 or not available():
            issues.add("budget" if remaining < 1 else "disabled")
            break
        _, title, terms = candidates[video_id]
        stats["caption_attempts"] += 1
        response = await _rpc({"op": "captions", "id": video_id, "terms": caption_terms},
                              min(CAPTIONS_TIMEOUT, remaining))
        transcript = response.get("text")
        if not isinstance(transcript, str) or not transcript.strip():
            error = response.get("error")
            issues.add("timeout" if error in ("timeout", "TimeoutExpired") else
                       "unavailable" if error else "no_transcript")
            continue
        excerpt = _excerpt(transcript[:7500], terms)
        if len(excerpt) < 30 or not _match(excerpt, terms):
            issues.add("filtered")
            continue
        url = f"https://www.youtube.com/watch?v={video_id}"
        uploaded = _date(response.get("date"))
        source = _line(response.get("title"), 220) or title
        channel = _line(response.get("channel"), 120)
        language = _line(response.get("language"), 12)
        lines.append(f"{source} — {url}\nСубтитры: {language or 'язык неизвестен'}. "
                     f"Дата публикации: {uploaded or 'неизвестна'}.")
        videos.append({"urls": [url], "upload_date": uploaded,
                       "title": source, "channel": channel, "automatic": response.get("automatic") is not False})
        excerpts.append({"url": url, "text": excerpt, "kind": "video", "upload_date": uploaded})
        stats["read"] += 1
        if len(excerpts) == 2:
            break
    if excerpts:
        return result("ok")
    default = "filtered" if stats["items"] else "no_results" if stats["search_responses"] else "no_query"
    return result(next((status for status in ("disabled", "timeout", "no_transcript", "budget", "unavailable", "filtered")
                        if status in issues), default))
