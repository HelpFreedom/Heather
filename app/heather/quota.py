"""Показания лимитов аккаунта Z.ai. Счётчики токенов Хизер в расчёте не участвуют."""
from __future__ import annotations

import asyncio
import http.client
import json
import time
from datetime import datetime
from urllib.parse import urlsplit

from . import config

_HOST = "api.z.ai"
_PATH = "/api/monitor/usage/quota/limit"
_WINDOWS = {(3, 5): "5 ч", (6, 1): "Неделя"}
_UNITS = {"CREDIT_LIMIT": "кредитов", "TOKENS_LIMIT": "токенов"}
TTL = 60


def enabled():
    url = config.BACKEND.get("env", {}).get("ANTHROPIC_BASE_URL", "")
    try:
        origin = urlsplit(url)
        return not config.DEV and origin.scheme == "https" and origin.hostname == _HOST
    except ValueError:
        return False


def _amount(n):
    return type(n) is int and 0 <= n < 2**53


def parse(doc):
    if not isinstance(doc, dict) or doc.get("success") is False or doc.get("code", 200) != 200:
        return []
    data = doc.get("data")
    rows = data.get("limits") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    limits = []
    for row in rows:
        if not isinstance(row, dict) or row.get("type") not in tuple(_UNITS):
            continue
        if not all(_amount(row.get(k)) for k in ("unit", "number")):
            continue
        label = _WINDOWS.get((row["unit"], row["number"]))
        pct = row.get("percentage")
        if not label or type(pct) not in (int, float) or not 0 <= pct <= 100:
            continue
        item = {"period": label, "percent": pct, "unit": _UNITS[row["type"]]}
        reset = row.get("nextResetTime")
        if _amount(reset) and 10**12 <= reset < 10**13:
            item["reset"] = reset / 1000
        total, left = row.get("usage"), row.get("remaining")
        if _amount(total) and _amount(left) and total > 0 and left <= total:
            item.update(total=total, remaining=left)
        limits.append(item)
    return sorted(limits, key=lambda item: item["period"] != "5 ч")


def _fetch():
    # Запрос отправляет только демон. Адрес фиксирован, переадресаций нет.
    token = config.load_secrets().get("ZAI_AUTH_TOKEN")
    if not token:
        return []
    conn = http.client.HTTPSConnection(_HOST, timeout=4)
    try:
        conn.request("GET", _PATH, headers={"Authorization": token, "Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                return []
            payload = response.read(65537)
            return parse(json.loads(payload)) if len(payload) <= 65536 else []
    finally:
        conn.close()


class Monitor:
    """Один общий запрос для ПК, телефона и heather-ctl. Ошибка не означает нулевой расход."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.at = None
        self.until = 0
        self.limits = []

    def _valid(self):
        return time.monotonic() < self.until and all(
            item.get("reset", float("inf")) > time.time() for item in self.limits)

    async def refresh(self):
        async with self.lock:
            if self._valid():
                return False
            try:
                rows = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=6)
            except (OSError, http.client.HTTPException, ValueError, RecursionError, asyncio.TimeoutError):
                rows = []
            self.at = time.time()
            self.until = time.monotonic() + TTL
            self.limits = [item for item in rows if item.get("reset", float("inf")) > self.at]
            return True

    def snapshot(self):
        if not self._valid():
            return {"state": "loading"}
        if not self.limits:
            return {"state": "unavailable"}
        return {"state": "ready", "checked": self.at, "limits": self.limits}


def describe(state, *, short=False):
    if not state:
        return ""
    if state["state"] == "loading":
        return "Z.ai · обновляю лимиты…"
    if state["state"] != "ready":
        return "Лимиты Z.ai недоступны"
    lines = []
    for row in state["limits"]:
        text = f"{row['period']} {row['percent']}%"
        if not short:
            if "remaining" in row:
                text += f" · осталось {row['remaining']:,} из {row['total']:,} {row['unit']}".replace(",", " ")
            if "reset" in row:
                text += f" · сброс {datetime.fromtimestamp(row['reset']):%d.%m %H:%M}"
        lines.append(text)
    if short:
        return "Z.ai · " + " · ".join(lines)
    return (f"Лимиты аккаунта Z.ai · использовано на {datetime.fromtimestamp(state['checked']):%H:%M}\n"
            + "\n".join(lines))
