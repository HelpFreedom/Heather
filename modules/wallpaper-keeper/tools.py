"""Инструменты wallpaper-keeper для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  wallpaper_set     — поставить готовую картинку (из heather/tmp/gen/ или heather/media/);
  wallpaper_status  — что на экране, лимиты, когда можно, пора ли;
  wallpaper_revert  — вернуть свои прежние обои из истории (только файлы модуля);
  wallpaper_list    — история;
  wallpaper_rate    — like/dislike текущим обоям.
Вся работа — в core.py; здесь только разбор запросов и тексты ответов.
"""

from __future__ import annotations

import json
import sys

from core import Keeper, WallError

PROTOCOL = "2025-06-18"
VERSION = "1.0.1"

FORCE = {"type": "boolean", "description": (
    "true — только если хозяин прямо сейчас сам попросил сменить обои: снимает тихие часы, "
    "двухчасовой интервал и паузу после его собственной смены. Суточные лимиты и запись экрана "
    "остаются в силе.")}

TOOLS = [
    {
        "name": "wallpaper_set",
        "description": (
            "Поставить обои на рабочий стол из готовой картинки. Картинку "
            "сначала нарисуй сама (image-gen, 16:9, игровой арт), сюда передай путь к файлу: только "
            "heather/tmp/gen/ или heather/media/ (абсолютный или от твоей папки). Модуль проверит "
            "файл (png/jpeg/webp без анимации, до 30 МБ, не меньше 1280×720, стороны от 1,3 до 2,4, "
            "не битый и не однотонный), при ширине меньше 2560 сделает увеличенную копию, положит "
            "копию в ~/pix/wall/heather/ и запустит скрипт хозяина wallpaper.sh: он ставит обои и "
            "перекрашивает бар, рамки, уведомления, терминалы, Telegram, Chrome и твой чат. Потом "
            "проверит через awww, что на всех мониторах именно этот файл; не вышло — вернёт прежние "
            "обои. Лимиты: не больше 3 смен в сутки и за 24 ч, между сменами 2 ч, тихие часы "
            "00:00–07:00, не во время записи экрана, 3 ч паузы после того, как хозяин сам менял "
            "обои. Отказ приходит с причиной и временем, когда можно. Работает до пары минут."),
        "inputSchema": {"type": "object", "properties": {
            "path": {"type": "string", "description": "картинка в heather/tmp/gen/ или heather/media/"},
            "why": {"type": "string", "description": "коротко, почему эти обои: контекст разговора, "
                                                     "время, музыка, работа (до 300 символов)"},
            "tags": {"type": "array", "items": {"type": "string"},
                     "description": "метки контекста, например [\"вечер\", \"Tycho\", \"робот\"]"},
            "seed": {"type": "integer", "description": "seed картинки, если его нет в .json рядом"},
            "force": FORCE},
            "required": ["path", "why"]},
    },
    {
        "name": "wallpaper_status",
        "description": (
            "Что сейчас на рабочем столе (по awww, на каждом мониторе), когда ты меняла обои "
            "последний раз, сколько смен сегодня и за 24 ч, можно ли сменить сейчас и если нет — "
            "почему и с какого времени, пора ли (due: 20 ч без смен и не тихие часы), когда хозяин "
            "сам менял обои и последние 5 записей истории. Ничего не меняет."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "wallpaper_revert",
        "description": (
            "Вернуть твои прежние обои из истории: только те, что ты сама поставила через "
            "wallpaper_set (файлы библиотеки ~/pix/wall/heather/, без dislike). Обои, которые "
            "хозяин ставил сам, и любые другие картинки из ~/pix/wall не возвращаются никогда. "
            "n=1 — твои предыдущие, n=2 — ещё раньше. Если твоих прежних обоев нет или их файл "
            "удалён — отказ с объяснением, экран не трогается. Это смена: те же лимиты и проверка, "
            "что и у wallpaper_set."),
        "inputSchema": {"type": "object", "properties": {
            "n": {"type": "integer", "minimum": 1, "maximum": 50, "description": "на сколько назад"},
            "why": {"type": "string", "description": "зачем (необязательно)"},
            "force": FORCE}},
    },
    {
        "name": "wallpaper_list",
        "description": (
            "История обоев, новые сверху: время, вид записи (set — ты поставила, revert — откат, "
            "owner — хозяин сменил сам, observed — оценка обоев вне истории; random встречается "
            "только в старых записях прежней версии), "
            "файл, why, tags, источник (файл и seed), результат, оценка."),
        "inputSchema": {"type": "object", "properties": {
            "n": {"type": "integer", "minimum": 1, "maximum": 200, "description": "сколько записей, по умолчанию 20"}}},
    },
    {
        "name": "wallpaper_rate",
        "description": (
            "Оценить обои, которые сейчас на экране, по реакции хозяина. like — файл защищён от "
            "чистки библиотеки. dislike — файл убирается из библиотеки (только если его создал "
            "модуль), сами обои остаются на экране до следующей смены; вернуть прежние — "
            "wallpaper_revert. Оценка и заметка пишутся в историю."),
        "inputSchema": {"type": "object", "properties": {
            "rating": {"type": "string", "enum": ["like", "dislike"]},
            "note": {"type": "string", "description": "что именно понравилось или нет (необязательно)"}},
            "required": ["rating"]},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


def _dump(d) -> str:
    return json.dumps(d, ensure_ascii=False, indent=1)


def call(keeper: Keeper, name: str, args: dict) -> dict:
    if not isinstance(args, dict):
        args = {}
    try:
        if name == "wallpaper_set":
            e = keeper.set(args.get("path"), args.get("why"), args.get("tags"),
                           bool(args.get("force")), args.get("seed"))
            return _text(f"Обои поставлены: {e['file']} ({e['time']}).\n" + _dump(
                {k: e.get(k) for k in ("id", "path", "why", "tags", "source", "size", "upscaled", "steps")}))
        if name == "wallpaper_revert":
            e = keeper.revert(args.get("n", 1), bool(args.get("force")), args.get("why") or "")
            return _text(f"Вернула обои: {e['file']}.\n" + _dump({"id": e["id"], "steps": e.get("steps")}))
        if name == "wallpaper_status":
            return _text(_dump(keeper.status()))
        if name == "wallpaper_list":
            return _text(_dump(keeper.listing(args.get("n", 20))))
        if name == "wallpaper_rate":
            r = keeper.rate(args.get("rating"), args.get("note") or "")
            msg = f"Записала {r['rating']} для {r['file']}."
            if r["removed"]:
                msg += " Файл убран из библиотеки; на экране обои пока те же (вернуть прежние — wallpaper_revert)."
            elif r["rating"] == "dislike" and not r["module_file"]:
                msg += " Файл не мой (не из библиотеки модуля) — его не трогаю."
            elif r["rating"] == "like":
                msg += " Чистка его не тронет."
            return _text(msg)
    except WallError as e:
        return _text(str(e), error=True)
    except Exception as e:  # noqa: BLE001 — ответ Хизер, а не падение сервера
        keeper.log(f"{name}: внутренняя ошибка {type(e).__name__}: {e}")
        return _text(f"внутренняя ошибка модуля: {type(e).__name__}: {e}", error=True)
    return _text(f"нет инструмента {name}", error=True)


def handle(keeper: Keeper, req: dict):
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "wallpaper-keeper", "version": VERSION}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "ping":
        return {}
    if method == "tools/call":
        return call(keeper, params.get("name"), params.get("arguments") or {})
    raise KeyError(method)


def serve(keeper: Keeper, stdin=sys.stdin, stdout=sys.stdout) -> None:
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32700, "message": "не JSON"}}) + "\n")
            stdout.flush()
            continue
        if not isinstance(req, dict) or "id" not in req:      # уведомления — без ответа
            continue
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": handle(keeper, req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601, "message": f"нет метода {req.get('method')}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32603, "message": str(e)}}
        stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        stdout.flush()


if __name__ == "__main__":
    serve(Keeper())
