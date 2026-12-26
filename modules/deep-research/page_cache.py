"""Bounded local snapshots of explicitly reusable public HTTPS page text."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Mapping
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit
from urllib.request import parse_http_list


MAX_AGE = 24 * 3600
MARKET_AGE = 15 * 60
MAX_ENTRIES = 500
MAX_BYTES = 32 * 1024 * 1024
MAX_ENTRY_BYTES = 1024 * 1024

_LIVE = re.compile(
    r"\b(?:сегодняшн\w*|сегодня|вчерашн\w*|вчера|сейчас|текущ\w*|актуальн\w*|свеж\w*|"
    r"последн\w*\s+(?:данн\w*|новост\w*|цен\w*|котиров\w*|решен\w*|изменен\w*|отч[её]т\w*|"
    r"событи\w*|дн\w*|недел\w*|сут\w*)|на данный момент|в реальном времени|на этой неделе|в этом месяце|"
    r"latest|currently|current|today|yesterday|this week|this month|right now|live)\b", re.I,
)
_MARKET = re.compile(
    r"\b(?:дивиденд\w*|котиров\w*|эмитент\w*|акци(?:[яийюе]|я(?:м|ми|х))|бирж\w*|тикер\w*|фьючерс\w*|"
    r"облигац\w*|рын[ок]к?\w*|moex|dividend\w*|stocks?|tickers?|quotes?|bonds?)\b", re.I,
)
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")
_NON_PUBLIC = {"localhost", "local", "internal", "lan", "home", "test", "invalid", "example", "onion", "arpa"}
_PRIVATE_PATH = re.compile(
    r"(?:^|/)(?:admin|account|auth|authorize|cart|checkout|login|log-in|logout|oauth2?|password|"
    r"pay|payment|profile|register|session|signin|sign-in|signup|token|unsubscribe)(?:/|$)", re.I,
)
_PRIVATE_KEY = re.compile(
    r"auth|cookie|credential|passw|session|token|secret|(?:api[_-]?)?key|signature|^sig$|^code$|^x-amz-", re.I,
)
_PRIVATE_VALUE = re.compile(r"(?:[\w.+-]+@[\w.-]+\.[\w.-]+|\beyJ[\w-]+\.[\w-]+\.[\w-]+)", re.I)
_URL_CONTROLS = re.compile(r"[\x00-\x20\x7f\\]")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+", re.I)
_DIGITS = re.compile(r"[0-9]{1,12}")
_ENTRY = re.compile(r"[0-9a-f]{64}\.json")


def age_limit(query: str) -> int:
    """Fresh lookup for explicitly current questions, a short window for market research."""
    if _LIVE.search(query):
        return 0
    if _MARKET.search(query):
        return MARKET_AGE
    return MAX_AGE


def url_key(url: str) -> str | None:
    """Use both the query and fragment as identity, including when they select page content."""
    if not isinstance(url, str) or len(url) > 4096 or _URL_CONTROLS.search(url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or not _HOST.fullmatch(host) or host.rsplit(".", 1)[-1] in _NON_PUBLIC
                or parts.username is not None or parts.port not in (None, 443)):
            return None
        path = unquote(parts.path, errors="strict")
        fragment = unquote(parts.fragment, errors="strict")
        if (re.search(r"[\x00-\x1f\x7f\\]", path + fragment) or _PRIVATE_PATH.search(path)
                or _PRIVATE_PATH.search(fragment) or _PRIVATE_VALUE.search(path + " " + fragment)):
            return None
        args = parse_qsl(parts.query, keep_blank_values=True, errors="strict", max_num_fields=40)
    except (ValueError, UnicodeError):
        return None
    public_market_code = host in {"www.moex.com", "moex.com"} and path == "/ru/issue.aspx"
    codes = [value for key, value in args if key.casefold() == "code"]
    for key, value in args:
        if _PRIVATE_VALUE.search(value) or len(value) > 512:
            return None
        if _PRIVATE_KEY.search(key) and not (public_market_code and key == "code" and len(codes) == 1
                                             and re.fullmatch(r"[A-Z][A-Z0-9]{0,11}", value)):
            return None
    return urlunsplit(("https", host, parts.path or "/", parts.query, parts.fragment))


def _headers(headers, name: str) -> list[str]:
    if hasattr(headers, "get_all"):
        return headers.get_all(name, [])
    if isinstance(headers, Mapping):
        return [str(value) for key, value in headers.items() if key.casefold() == name.casefold()]
    return []


def _unique_header(headers, name: str) -> str | None:
    values = _headers(headers, name)
    if len(values) > 1:
        raise ValueError("ambiguous freshness header")
    return values[0].strip() if values else None


def _http_date(value: str) -> float:
    stamp = parsedate_to_datetime(value)
    return stamp.replace(tzinfo=timezone.utc).timestamp() if stamp.tzinfo is None else stamp.timestamp()


def cache_policy(headers, *, authenticated: bool = False, now: float | None = None) -> dict | None:
    """Translate trusted anonymous HTTP 200 response headers into bounded cache metadata."""
    if authenticated or _headers(headers, "Set-Cookie") or _headers(headers, "Set-Cookie2"):
        return None
    vary = ",".join(_headers(headers, "Vary"))
    if any(name.strip().lower() not in ("", "accept-encoding") for name in vary.split(",")):
        return None
    directives = ",".join(_headers(headers, "Cache-Control"))
    if len(directives) > 4096:
        return None
    parsed = {}
    for directive in parse_http_list(directives):
        key, _, value = directive.partition("=")
        name = key.strip().lower()
        if not _HEADER_NAME.fullmatch(name) or name in parsed:
            return None
        parsed[name] = value.strip()
    if {"private", "no-store", "no-cache"} & parsed.keys():
        return None
    try:
        now = time.time() if now is None else now
        date = _unique_header(headers, "Date")
        date_at = _http_date(date) if date is not None else now
        age = _unique_header(headers, "Age")
        if age is not None and not _DIGITS.fullmatch(age):
            return None
        elapsed = max(0, now - date_at, int(age or "0"))
        age_directives = [parsed[name] for name in ("max-age", "s-maxage") if name in parsed]
        if age_directives:
            age_directives = [value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value
                              for value in age_directives]
            if any(not _DIGITS.fullmatch(value) for value in age_directives):
                return None
            fresh_for = min(map(int, age_directives)) - elapsed
        else:
            expires = _unique_header(headers, "Expires")
            if "public" not in parsed or expires is None:
                return None
            fresh_for = _http_date(expires) - date_at - elapsed
        seconds = int(min(fresh_for, MAX_AGE))
        return {"fresh_for": seconds, "requires_revalidation": False} if seconds > 0 else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


class PageCache:
    def __init__(self, state: Path, *, clock=time.time, max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_BYTES):
        self.directory = Path(state) / "page-cache-v1"
        self.clock = clock
        self.max_entries = max_entries
        self.max_bytes = max_bytes

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.directory / f"{digest}.json"

    def _safe_directory(self) -> bool:
        info = self.directory.stat(follow_symlinks=False)
        return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not (info.st_mode & 0o077)

    def _load(self, path: Path) -> dict | None:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > MAX_ENTRY_BYTES):
                    return None
                record = json.loads(handle.read(MAX_ENTRY_BYTES + 1))
                return record if isinstance(record, dict) else None
        except (OSError, ValueError, RecursionError):
            return None

    @contextlib.contextmanager
    def _lock(self):
        fd = os.open(self.directory / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def get(self, url: str, *, max_age: int = MAX_AGE) -> dict | None:
        key = url_key(url)
        if not key or max_age <= 0:
            return None
        try:
            if not self._safe_directory():
                return None
            record = self._load(self._path(key))
        except OSError:
            return None
        if not record or record.get("requested_url") != key or not url_key(record.get("url")):
            return None
        fetched_at, expires_at = record.get("fetched_at"), record.get("expires_at")
        if type(fetched_at) not in (int, float) or type(expires_at) not in (int, float):
            return None
        now = self.clock()
        if not fetched_at <= now < min(expires_at, fetched_at + MAX_AGE, fetched_at + max_age):
            return None
        values = {name: record.get(name) for name in ("url", "text", "title", "route", "reader")}
        if not all(isinstance(value, str) for value in values.values()) or not values["text"]:
            return None
        if values["reader"] not in ("browser", "http"):
            return None
        return {**values, "requested_url": url, "fetched_at": fetched_at, "expires_at": expires_at,
                "ok": True, "cached": True, "error": ""}

    def put(self, url: str, page: dict) -> bool:
        if page.get("ok") is not True or page.get("cached"):
            return False
        key, final = url_key(url), url_key(page.get("url"))
        if not key or not final:
            return False
        # Browser display URLs can omit query parameters or fragment routes that affect the extracted text.
        if page.get("reader") == "browser" and any(
                original and original != actual for original, actual in zip(urlsplit(key)[3:], urlsplit(final)[3:])):
            return False
        path = self._path(key)
        now = self.clock()
        observed = page.get("fetched_at")
        observed_at = observed if type(observed) in (int, float) and 0 <= observed <= now else None
        fetched_at = observed_at if observed_at is not None else now
        policy = page.get("cache_policy")
        lifetime = policy.get("fresh_for") if isinstance(policy, dict) else None
        text = page.get("text")
        if (type(lifetime) is not int or lifetime <= 0 or policy.get("requires_revalidation") is not False
                or not isinstance(text, str) or not 200 <= len(text) <= MAX_ENTRY_BYTES or page.get("browser_reason")):
            self._invalidate(path, observed_at)
            return False
        expires_at = fetched_at + min(lifetime, MAX_AGE)
        if expires_at <= now:
            return False
        record = {"requested_url": key, "url": final, "text": text,
                  "title": str(page.get("title") or "")[:200], "route": str(page.get("route") or "")[:60],
                  "reader": "browser" if page.get("reader") == "browser" else "http",
                  "fetched_at": fetched_at, "expires_at": expires_at}
        try:
            data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
            if len(data) > min(MAX_ENTRY_BYTES, self.max_bytes) or self.max_entries < 1:
                return False
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self._safe_directory():
                return False
            with self._lock():
                previous = self._load(path)
                if previous and isinstance(previous.get("fetched_at"), (float, int)) and previous["fetched_at"] > fetched_at:
                    return False
                self._write(path, data, expires_at)
                self._prune_locked(now, keep=path)
            return True
        except (OSError, UnicodeError):
            return False

    def _write(self, path: Path, data: bytes, expires_at: float) -> None:
        fd, temp = tempfile.mkstemp(dir=self.directory, prefix=".entry-", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            os.utime(temp, (expires_at, expires_at))
            os.replace(temp, path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temp)

    def _invalidate(self, path: Path, observed_at: float | None) -> None:
        if observed_at is None:
            return
        with contextlib.suppress(OSError):
            if not self._safe_directory():
                return
            with self._lock():
                previous = self._load(path)
                if previous and isinstance(previous.get("fetched_at"), (float, int)) and previous["fetched_at"] <= observed_at:
                    path.unlink()

    def prune(self) -> None:
        with contextlib.suppress(OSError):
            if self._safe_directory():
                with self._lock():
                    self._prune_locked(self.clock())

    def _prune_locked(self, now: float, *, keep: Path | None = None) -> None:
        entries = []
        for path in self.directory.iterdir():
            entry = _ENTRY.fullmatch(path.name)
            if not entry and not (path.name.startswith(".entry-") and path.suffix == ".tmp"):
                continue
            with contextlib.suppress(OSError):
                info = path.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    continue
                if entry:
                    if info.st_mtime <= now:
                        path.unlink()
                    else:
                        entries.append((info.st_mtime, path, info.st_size))
                elif info.st_mtime < now - 3600:
                    path.unlink()
        total = sum(size for _, _, size in entries)
        count = len(entries)
        for _, path, size in sorted(entries):
            if count <= self.max_entries and total <= self.max_bytes:
                break
            if path != keep:
                with contextlib.suppress(OSError):
                    path.unlink()
                    count -= 1
                    total -= size
