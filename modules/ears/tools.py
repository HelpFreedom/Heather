"""Инструменты «Ушей» для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  listen_system — послушать звук компьютера и распознать речь (до 120 с);
  listen_mic    — послушать микрофон (до 60 с), только по явному вызову;
  now_playing   — что играет, без записи;
  ears_status   — флаг микрофона, лимит, когда слушала.
"""

from __future__ import annotations

import json
import sys

from ears import COOLDOWN, MIC_DEFAULT, MIC_MAX, SYSTEM_DEFAULT, SYSTEM_MAX, Ears

PROTOCOL = "2025-06-18"
_LANG = {"type": "string",
         "description": "язык речи: «auto» (по умолчанию, определю сама), «ru», «en» и т. п."}

TOOLS = [
    {
        "name": "listen_system",
        "description": (
            f"Послушать, что звучит на компьютере хозяина (видео, музыка, звонок), и распознать "
            f"речь локальным whisper. Пишет звук выхода по умолчанию {SYSTEM_DEFAULT} с "
            f"(максимум {SYSTEM_MAX}), распознаёт и сразу удаляет запись; возвращает текст с "
            f"разметкой времени [м:сс–м:сс]. Тишину и звук без слов скажет честно, без whisper. "
            f"Жёсткий лимит: одно прослушивание (система или микрофон) раз в {COOLDOWN // 60} "
            f"минут, во время записи экрана не работает. Сначала проверь now_playing — может, "
            f"этого хватит. Если это звонок или чужой разговор, не пересказывай содержание "
            f"без просьбы хозяина. Скрытое как [скрыто] не пытайся восстановить."),
        "inputSchema": {"type": "object", "properties": {
            "seconds": {"type": "integer", "minimum": 2, "maximum": SYSTEM_MAX,
                        "description": f"сколько секунд слушать (по умолчанию {SYSTEM_DEFAULT})"},
            "language": _LANG}},
    },
    {
        "name": "listen_mic",
        "description": (
            f"Послушать микрофон хозяина и распознать речь. Только когда это действительно "
            f"нужно и уместно — никакого постоянного прослушивания. {MIC_DEFAULT} с по "
            f"умолчанию, максимум {MIC_MAX}. Каждое открытие микрофона записывается в журнал "
            f"модуля, хозяин его видит. Если речи нет, ответ так и скажет («речи нет, фоновый "
            f"шум»). Не "
            f"придумывай слова. Общий лимит с listen_system — раз в {COOLDOWN // 60} минут; во "
            f"время записи экрана не работает. Если хозяин выключил микрофон (mic_enabled), "
            f"включить его может только он."),
        "inputSchema": {"type": "object", "properties": {
            "seconds": {"type": "integer", "minimum": 2, "maximum": MIC_MAX,
                        "description": f"сколько секунд слушать (по умолчанию {MIC_DEFAULT})"},
            "language": _LANG}},
    },
    {
        "name": "now_playing",
        "description": (
            "Без записи и без лимита: что сейчас играет на компьютере. Выход по умолчанию и его "
            "состояние, какие приложения выводят звук (и на паузе ли), что показывают плееры "
            "(исполнитель, название — MPRIS), и занят ли микрофон другим приложением (например, "
            "идёт звонок)."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ears_status",
        "description": ("Состояние ушей: включён ли микрофон хозяином, можно ли слушать сейчас "
                        "или через сколько минут, сколько раз слушала и когда открывала "
                        "микрофон."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, ears: Ears | None = None):
        self.ears = ears or Ears()

    def call(self, name: str, args: dict) -> dict:
        if not isinstance(args, dict):
            args = {}
        if name == "listen_system":
            ok, text = self.ears.listen_system(args.get("seconds"), args.get("language"))
        elif name == "listen_mic":
            ok, text = self.ears.listen_mic(args.get("seconds"), args.get("language"))
        elif name == "now_playing":
            ok, text = self.ears.now_playing()
        elif name == "ears_status":
            ok, text = self.ears.status()
        else:
            return _text(f"нет инструмента {name}", True)
        return _text(text, not ok)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ears", "version": "1.0.0"}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            try:
                return self.call(str(params.get("name", "")), params.get("arguments") or {})
            except Exception as e:  # noqa: BLE001 — инструмент не должен ронять сервер
                return _text(f"ошибка в модуле ears: {type(e).__name__}: {str(e)[:200]}", True)
        raise KeyError(method)

    def respond(self, line: str) -> str | None:
        line = line.strip()
        if not line:
            return None
        try:
            req = json.loads(line)
        except ValueError:
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}})
        if not isinstance(req, dict) or "id" not in req:   # уведомления — без ответа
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
    server = Server()
    for line in sys.stdin:
        out = server.respond(line)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
