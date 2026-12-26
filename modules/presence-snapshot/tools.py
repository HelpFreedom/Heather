"""Инструменты presence-snapshot для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  presence_snapshot(reason, count=1) — снять кадр(ы) с веб-камеры, вернуть пути к JPEG;
  presence_clear()                   — сразу удалить кадры;
  presence_status()                  — есть ли камера, свободна ли, сколько auto-проверок осталось.

Камера открывается только внутри presence_snapshot (и на долю секунды без потока в
presence_status). Фоновых опросов нет; единственный таймер удаляет файлы кадров.
"""

from __future__ import annotations

import json
import signal
import sys

import core

PROTOCOL = "2025-06-18"

TOOLS = [
    {
        "name": "presence_snapshot",
        "description": (
            "Снять кадр с веб-камеры и вернуть путь к JPEG — посмотри его через Read. Камера "
            "включается только на время вызова (1–2 с, для нескольких кадров дольше) и сразу "
            "выключается; кадры в сеть не уходят.\n"
            "reason=\"auto\" — твоя проверка, сидит ли хозяин за компьютером, когда он давно не "
            "активен (например, перед тем как остановить куб). Один кадр ~640 px. Не чаще раза "
            "в 5 минут и не больше 30 раз в сутки, иначе отказ с причиной.\n"
            "reason=\"owner\" — только когда хозяин сам попросил в чате посмотреть (показать вещь, "
            "деталь, чертёж). 1–5 кадров ~1280 px с паузой ~1 с, чтобы он успел повернуть "
            "предмет. Не больше 30 вызовов в час. Не используй owner, чтобы обойти лимиты auto.\n"
            "Следующий снимок перезаписывает прежние кадры; все кадры удаляются через 10 минут "
            "или по presence_clear. Не копируй и не отправляй кадры без просьбы хозяина. Если "
            "камера занята (видеозвонок) — вернётся ошибка, ничего не сломается; не повторяй сразу."),
        "inputSchema": {"type": "object", "properties": {
            "reason": {"type": "string", "enum": list(core.REASONS),
                       "description": "auto — твоя проверка присутствия; owner — хозяин сам попросил"},
            "count": {"type": "integer", "minimum": 1, "maximum": 5, "default": 1,
                      "description": "Сколько кадров: для auto всегда 1, для owner 1–5"}},
            "required": ["reason"]},
    },
    {
        "name": "presence_clear",
        "description": ("Сразу удалить все сохранённые кадры с камеры (иначе они удалятся сами "
                        "через 10 минут). Камеру не включает."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "presence_status",
        "description": (
            "Сводка без съёмки: есть ли веб-камера, свободна ли она или занята другой программой "
            "(проверка не включает камеру и светодиод), сколько auto-проверок осталось на "
            "сегодня и когда можно следующую, сколько снимков по просьбе хозяина за час, какие "
            "кадры сейчас лежат и когда удалятся."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, snap: core.Snapshotter | None = None):
        self.snap = snap or core.Snapshotter()

    def call(self, name, args: dict) -> dict:
        try:
            if name == "presence_snapshot":
                ok, text = self.snap.snapshot(args.get("reason"), args.get("count", 1))
            elif name == "presence_clear":
                ok, text = self.snap.clear()
            elif name == "presence_status":
                ok, text = self.snap.status()
            else:
                return _text(f"нет инструмента {str(name)[:40]}", True)
        except Exception as e:  # noqa: BLE001
            return _text(f"внутренняя ошибка модуля: {type(e).__name__}", True)
        return _text(text, not ok)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "presence-snapshot", "version": "1.0.0"}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            return self.call(params.get("name"), args)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        """Одна входная строка → одна строка ответа (или None для уведомлений и пустых строк)."""
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}})
        if not isinstance(req, dict) or "id" not in req:      # уведомления — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {str(req.get('method'))[:60]}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32603, "message": f"внутренняя ошибка: {type(e).__name__}"}}
        return json.dumps(resp, ensure_ascii=False)


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    # SIGTERM от демона → обычный выход через finally, чтобы кадры удалились
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    server = Server()
    try:
        server.snap.startup()              # просроченные кадры — прочь, на остальные — таймер
    except Exception:  # noqa: BLE001
        pass
    try:
        for line in sys.stdin:
            out = server.respond(line)
            if out is not None:
                sys.stdout.write(out + "\n")
                sys.stdout.flush()
    finally:
        try:
            server.snap.shutdown()         # сессия кончилась — кадры больше не нужны
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
