"""Инструменты work-watch для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  summary      — что хозяин делал сегодня (или в другой день из последних 14);
  recent_days  — коротко по дням;
  screen_text  — текст с активного монитора (редко: не чаще раза в 30 минут).

Данные берутся из state/work.json, который ведёт датчик. Сам сервер ничего не копит.
"""

from __future__ import annotations

import json
import os
import sys
import time

from core import STATE_FILE, load_state, recent_days, summary
from screen import MONITOR_RE, ScreenReader

PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "summary",
        "description": (
            "Сводка, чем хозяин занимался за компьютером: сколько был активен, топ приложений "
            "по времени, сколько работает без перерыва и когда был последний перерыв "
            "(перерыв — простой от 5 минут), что сейчас в фокусе и как долго. День считается "
            "с 05:00. Подходит для итога дня, напоминания о перерыве и чтобы понять, не "
            "застрял ли он (долго в одном окне). Содержимое окон не читает."),
        "inputSchema": {"type": "object", "properties": {
            "day": {"type": "string",
                    "description": "«сегодня» (по умолчанию), «вчера» или дата ГГГГ-ММ-ДД"},
            "details": {"type": "boolean",
                        "description": "добавить главные (обрезанные) заголовки окон по приложениям"}}},
    },
    {
        "name": "recent_days",
        "description": ("Коротко по дням: сколько был активен, с какого до какого часа, "
                        "перерывы и топ-3 приложения. Пригодится, чтобы показать его путь фактами."),
        "inputSchema": {"type": "object", "properties": {
            "days": {"type": "integer", "description": "сколько последних дней, 1–14 (по умолчанию 7)"}}},
    },
    {
        "name": "screen_text",
        "description": (
            "Прочитать текст на экране хозяина: снимок активного монитора, распознавание "
            "(tesseract), снимок сразу удаляется. Редкая вещь — только когда действительно "
            "нужно разобрать, что у него на экране: жёсткий лимит раз в 30 минут. Во время "
            "записи экрана не работает. Похожее на пароли, токены и ключи скрыто — не пытайся "
            "восстановить. Чужие переписки по содержанию не пересказывай."),
        "inputSchema": {"type": "object", "properties": {
            "monitor": {"type": "string",
                        "description": "имя монитора (DP-2, eDP-1, HDMI-A-2); по умолчанию — активный"}}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, state_file=STATE_FILE, reader: ScreenReader | None = None, query=None,
                 clock=time.time):
        self.state_file = state_file
        self.reader = reader or ScreenReader()
        self.query = query
        self.clock = clock

    def _query(self):
        if self.query is None:
            from wlwatch import query_once
            self.query = query_once
        try:
            return self.query()
        except Exception:
            return None

    def _monitor(self, wanted: str | None) -> tuple[str | None, str | None]:
        """(монитор, ошибка)."""
        now = self.clock()
        live = self._query()
        st = load_state(self.state_file)
        known = set(live["monitors"]) if live else set(st.get("monitors") or [])
        if wanted:
            wanted = wanted.strip()
            if not MONITOR_RE.match(wanted) or (known and wanted not in known):
                names = ", ".join(sorted(known)) or "неизвестны"
                return None, f"Нет монитора «{wanted[:40]}». Мониторы: {names}."
            return wanted, None
        if live and live.get("active") is not None and live["active"].monitor:
            return live["active"].monitor, None
        cur = st.get("current") or {}
        if cur.get("monitor") and cur.get("seen") and now - cur["seen"] <= 120:
            return cur["monitor"], None
        return None, "Не удалось узнать активный монитор."

    def call(self, name: str, args: dict) -> dict:
        now = self.clock()
        if name == "summary":
            st = load_state(self.state_file, now)
            return _text(summary(st, now, args.get("day"), bool(args.get("details"))))
        if name == "recent_days":
            try:
                n = int(args.get("days") or 7)
            except (TypeError, ValueError):
                n = 7
            return _text(recent_days(load_state(self.state_file, now), now, n))
        if name == "screen_text":
            left = self.reader.wait_left()
            if left > 0:
                return _text(f"Смотреть экран можно не чаще раза в 30 минут. Следующий раз — "
                             f"через {max(1, int(left // 60 + 0.999))} мин.", True)
            mon, err = self._monitor(args.get("monitor"))
            if err:
                return _text(err, True)
            ok, text = self.reader.read(mon)
            return _text(text, not ok)
        return _text(f"нет инструмента {name}", True)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "work-watch", "version": "1.0.0"}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            return self.call(str(params.get("name", "")), args)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return None
        if not isinstance(req, dict) or "id" not in req:     # уведомление — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {req.get('method')}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32603, "message": str(e)}}
        return json.dumps(resp, ensure_ascii=False)


def main() -> None:
    try:
        os.nice(19)
    except OSError:
        pass
    os.umask(0o077)
    server = Server()
    for line in sys.stdin:
        out = server.respond(line)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
