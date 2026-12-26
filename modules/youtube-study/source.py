"""Поиск YouTube и чтение одного трека субтитров."""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory


VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
TIME = re.compile(r"^((?:\d+:)?\d{2}:\d{2})\.\d{3}\s+-->\s+")
LANGS = ("ru", "en", "en-orig", "en-US", "en-GB")
MAX_TRACK_BYTES = 512_000
MAX_ROWS = 5
COMMAND = (
    "/usr/bin/yt-dlp", "--ignore-config", "--no-plugin-dirs", "--no-remote-components",
    "--no-cookies", "--no-cookies-from-browser", "--no-cache-dir",
    "--socket-timeout", "5", "--retries", "0", "--extractor-retries", "0",
    "--no-progress", "--no-warnings",
)
SEARCH_FIELDS = "playlist:%(entries.:.{id,title,description,channel})j"
SUB_FIELDS = "%(.{id,title,channel,upload_date,subtitles})j"


def line(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def upload_date(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}", value):
        return ""
    try:
        return datetime.strptime(value, "%Y%m%d").date().isoformat()
    except ValueError:
        return ""


def run(argv: list[str], cwd: Path, timeout: float, *, search_output: bool = False) -> list[dict]:
    env = {"PATH": os.defpath, "HOME": str(cwd), "LANG": "C.UTF-8"}
    output = subprocess.run([*COMMAND, *argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, check=False)
    if search_output:
        output.check_returncode()
        if not output.stdout or len(output.stdout) > MAX_TRACK_BYTES:
            raise ValueError("missing or oversized playlist response")
        entries = json.loads(output.stdout)
        if not isinstance(entries, list):
            raise ValueError("invalid playlist response")
        return [row for row in entries[:MAX_ROWS] if isinstance(row, dict)]
    rows = []
    for row in output.stdout.splitlines()[:MAX_ROWS]:
        if len(row) > MAX_TRACK_BYTES:
            continue
        try:
            data = json.loads(row)
        except ValueError:
            continue
        if isinstance(data, dict):
            rows.append(data)
    if not rows:
        output.check_returncode()
    return rows


def search(query: str) -> list[dict]:
    query = line(query, 300)
    if not query:
        return []
    with TemporaryDirectory(prefix="heather-video-search-") as directory:
        rows = run(["--use-extractors", "^youtube:search$", "--flat-playlist", "--simulate",
                    "--print", SEARCH_FIELDS,
                    "--", f"ytsearch{MAX_ROWS}:{query}"], Path(directory), 9, search_output=True)
    return [{key: line(r.get(key), limit) for key, limit in
             (("id", 11), ("title", 220), ("channel", 120), ("description", 400))}
            for r in rows if isinstance(r.get("id"), str) and VIDEO_ID.fullmatch(r["id"])]


def vtt(text: str) -> str:
    """Убирает разметку и повторы скользящих автосубтитров. Начало фразы — по таймкоду."""
    entries = []
    stamp = ""
    part: list[str] = []
    previous: list[str] = []

    def commit() -> None:
        if not stamp or not part:
            return
        body = line(html.unescape(re.sub(r"<[^>]*>", "", " ".join(part))), 2000)
        words = body.split()
        overlap = min(len(previous), len(words))
        while overlap and previous[-overlap:] != words[:overlap]:
            overlap -= 1
        if words[overlap:]:
            entries.append(f"[{stamp}] " + " ".join(words[overlap:]))
        previous[:] = words

    for row in text.splitlines():
        match = TIME.match(row)
        if match or not row.strip():
            commit()
            stamp = match[1] if match else ""
            part.clear()
        elif stamp:
            part.append(row)
    commit()
    return "\n".join(entries)


def relevant_cues(text: str, terms: list[str]) -> str:
    rows = text.splitlines()
    if len(text) <= 7500:
        return text
    scores = [sum(t in row.casefold().replace("ё", "е") for t in terms) for row in rows]
    chosen = set()
    size = 0
    for i in sorted(range(len(rows)), key=lambda i: -scores[i]):
        if not scores[i] and chosen:
            break
        for pos in range(max(0, i - 1), min(len(rows), i + 2)):
            if pos not in chosen:
                if len(rows[pos]) + size + 1 > 7500:
                    break
                chosen.add(pos)
                size += len(rows[pos]) + 1
        if not scores[i] or size >= 7000:
            break
    return "\n".join(rows[i] for i in sorted(chosen)) if any(scores) else text[:7500].rsplit("\n", 1)[0]


def captions(video_id: str, terms: list[str]) -> dict:
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id):
        return {}
    with TemporaryDirectory(prefix="heather-video-captions-") as directory:
        path = Path(directory)
        rows = run(["--use-extractors", "^youtube$", "--no-playlist", "--skip-download",
                    "--no-simulate", "--write-subs",
                    "--write-auto-subs", "--sub-langs", ",".join(LANGS), "--sub-format", "vtt",
                    "--output", "%(id)s.%(ext)s", "--print", SUB_FIELDS,
                    "--", f"https://www.youtube.com/watch?v={video_id}"], path, 12)
        if not rows or rows[0].get("id") != video_id:
            return {}
        info = rows[0]
        author = info.get("subtitles") or {}
        for lang in sorted(LANGS, key=lambda lang: lang not in author):
            track = path / f"{video_id}.{lang}.vtt"
            if not track.is_file() or track.stat().st_size > MAX_TRACK_BYTES:
                continue
            text = vtt(track.read_text("utf-8", errors="replace"))
            if text:
                return {"text": relevant_cues(text, terms), "language": lang,
                        "automatic": lang not in author, "channel": line(info.get("channel"), 120),
                        "title": line(info.get("title"), 220), "date": upload_date(info.get("upload_date"))}
    return {}


def main() -> None:
    try:
        request = json.loads(sys.stdin.buffer.readline(4096))
        if request.get("op") == "search":
            result = {"items": search(request.get("query", ""))}
        elif request.get("op") == "captions":
            terms = [line(t, 40).casefold() for t in (request.get("terms") or [])[:12]]
            result = captions(request.get("id"), [t for t in terms if t])
        else:
            result = {"error": "unknown_operation"}
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError) as e:
        result = {"error": type(e).__name__}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
