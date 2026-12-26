"""Read selected public pages through the local, read-only browser bridge."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

import gather

PAGE_TIMEOUT = 12.0
JOB_BUDGET = 50.0
MAX_ATTEMPTS = 10
FIRST_ATTEMPTS = 8
BUSY_WAIT = 2.5
BUSY_POLL = 0.25
SOCKET_MARGIN = 1.5
MAX_MESSAGE = 180_000
PREFERRED_HOSTS = (*gather.PRIMARY, "docs.python.org", "docs.blender.org", "docs.github.com",
                   "developer.mozilla.org", "learn.microsoft.com", "docs.godotengine.org",
                   "docs.unity3d.com", "dev.epicgames.com")
GLOBAL_FAILURES = {"unavailable", "disabled", "disconnected", "no_window", "paused"}


def eligible(url: str) -> bool:
    if not isinstance(url, str) or not gather.readable(url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.username is None and parsed.password is None
                and parsed.port in (None, 443 if parsed.scheme == "https" else 80))
    except ValueError:
        return False


def preferred(url: str) -> bool:
    if not eligible(url):
        return False
    host = gather.host_of(url)
    return any(host == domain or host.endswith("." + domain) for domain in PREFERRED_HOSTS)


def socket_path() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "heather/browser.sock"


def _request(url: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    payload = {"op": "read", "args": {"url": url, "timeout_ms": max(1, int((timeout - SOCKET_MARGIN) * 1000))}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(socket_path()))
        conn.settimeout(max(0.001, deadline - time.monotonic()))
        conn.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        buffer = bytearray()
        while len(buffer) <= MAX_MESSAGE:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            conn.settimeout(remaining)
            chunk = conn.recv(min(16_384, MAX_MESSAGE + 1 - len(buffer)))
            if not chunk:
                break
            buffer.extend(chunk)
            end = buffer.find(b"\n")
            if end != -1 and end <= MAX_MESSAGE:
                result = json.loads(buffer[:end])
                if isinstance(result, dict):
                    return result
                break
    raise ValueError("invalid browser bridge response")


def read(url: str, timeout: float) -> tuple[dict | None, str]:
    if not eligible(url):
        return None, "ineligible"
    started = time.monotonic()
    budget = min(PAGE_TIMEOUT, timeout)
    deadline = started + budget
    busy_deadline = started + min(BUSY_WAIT, budget / 3)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "timeout"
            response = _request(url, remaining)
            error = response.get("error")
            if response.get("ok") is True or not isinstance(error, dict) or error.get("code") != "busy":
                break
            if time.monotonic() + BUSY_POLL >= busy_deadline:
                return None, "busy"
            time.sleep(BUSY_POLL)
    except TimeoutError:
        return None, "timeout"
    except OSError:
        return None, "unavailable"
    except ValueError:
        return None, "bad_response"
    if response.get("ok") is not True:
        error = response.get("error")
        code = error.get("code", "") if isinstance(error, dict) else ""
        if code in ("non_public", "forbidden"):
            return None, "blocked"
        allowed = GLOBAL_FAILURES | {"timeout", "not_approved", "blocked", "empty", "busy", "http_denied",
                                     "http_error", "network_error", "certificate_error", "page_inaccessible",
                                     "document_changed", "source_unverifiable", "limit"}
        return None, code if isinstance(code, str) and code in allowed else "read_failed"
    result = response.get("result")
    if not isinstance(result, dict):
        return None, "bad_response"
    final = result.get("url")
    if not eligible(final):
        return None, "blocked"
    text, title = result.get("text"), result.get("title")
    if isinstance(text, str) and gather.access_challenge(title if isinstance(title, str) else "", text):
        return None, "blocked"
    if not isinstance(text, str) or len(" ".join(text.split())) < 200:
        return None, "empty"
    page = {"url": final, "requested_url": url, "title": " ".join(title.split())[:200]
            if isinstance(title, str) else "", "text": text[:gather.PAGE_MAX_BYTES],
            "ok": True, "route": "браузер", "reader": "browser", "error": ""}
    policy = result.get("cache_policy")
    if isinstance(policy, dict):
        fresh_for, revalidate = policy.get("fresh_for"), policy.get("requires_revalidation")
        if type(fresh_for) is int and 0 <= fresh_for <= 86400 and type(revalidate) is bool:
            page["cache_policy"] = {"fresh_for": fresh_for, "requires_revalidation": revalidate}
    return page, "ok"
