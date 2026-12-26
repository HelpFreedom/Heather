"""Инструменты ad-calendar для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

Календарь рекламы хозяина в QtNotes и учёт (время, формат, цена, оплата).
Вся работа — в core.py; здесь только описания инструментов, разбор запросов и ответы.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from core import AdCalendar, CalendarError
from reminders import Reminders

PROTOCOL = "2025-06-18"
VERSION = "1.1.0"
STATE_DIR = Path(__file__).resolve().parent / "state"

S = {"type": "string"}
DATE = {"type": "string", "description": "ГГГГ-ММ-ДД"}
CHANNEL = {"type": "string", "description": "Уточни канал из локального списка каналов."}
CHANNEL_FILTER = {"type": "string", "description": "Название или код канала. Значение other выбирает прочие цвета."}
TIME = {"type": "string", "description": "Время публикации ЧЧ:ММ по Москве, например 12:00"}
FMT = {"type": "string", "description": (
    "Формат «H/D»: H часов в топе ленты, D часов в ленте до удаления (1/24, 2/48). "
    "Другое значение сохраню как есть строкой.")}
PRICE = {"type": "number", "description": "Цена в рублях"}
PAID = {"type": "boolean", "description": "Оплачено ли"}
EXCH = {"type": "boolean", "description": (
    "Реклама с биржи: биржа платит сама, напоминать об оплате не нужно. Если не указать — "
    "биржей считаю событие со словом «биржа» в названии.")}
NOTE = {"type": "string", "description": "Короткая заметка для себя (до 300 символов)"}
EID = {"type": "string", "description": "id события из calendar_list"}

TOOLS = [
    {"name": "calendar_list",
     "description": (
         "События календаря рекламы хозяина (QtNotes) за даты: по умолчанию с сегодня на 30 "
         "дней. У каждого: id, дата, название, канал (по цвету), чья метка (моя/его), "
         "биржа ли, и мой учёт, если есть: время, формат, цена, оплата. Перед ответом "
         "сверяю учёт с календарём; если хозяин что-то удалил или перенёс, это будет в "
         "поле «сверка»."),
     "inputSchema": {"type": "object", "properties": {
         "from": DATE, "to": DATE, "channel": CHANNEL_FILTER}}},
    {"name": "calendar_free",
     "description": (
         "Свободные дни канала с from по to (не больше 92 дней): дни, где в этом канале "
         "ещё нет рекламы, и занятые дни с тем, кто стоит (учитываю и его, и мои метки)."),
     "inputSchema": {"type": "object", "properties": {
         "channel": CHANNEL, "from": DATE, "to": DATE},
         "required": ["channel", "from", "to"]}},
    {"name": "ad_add",
     "description": (
         "Поставить мою метку рекламы в календарь хозяина (через код QtNotes, уйдёт и на "
         "телефон). Название будет «<рекламодатель> <формат> 🖤». Отказ, если в этом канале "
         "на эту дату уже стоит реклама (его правило: две в один день в одном канале — "
         "никогда); в отказе скажу, кто уже стоит. Время, формат, цену и оплату запоминаю "
         "в учёте модуля. Ставь только то, о чём хозяин сам сказал."),
     "inputSchema": {"type": "object", "properties": {
         "channel": CHANNEL, "date": DATE,
         "advertiser": {"type": "string", "description": "Рекламодатель (до 80 символов)"},
         "time": TIME, "fmt": FMT, "price_rub": PRICE, "paid": PAID, "exchange": EXCH,
         "note": NOTE},
         "required": ["channel", "date", "advertiser"]}},
    {"name": "ad_note",
     "description": (
         "Записать учёт к любому событию календаря (его или моему) по id: время, формат, "
         "цена, оплата, биржа, рекламодатель, заметка. Сам календарь не меняю. Так "
         "дополняю его метки, где обычно только имя рекламодателя."),
     "inputSchema": {"type": "object", "properties": {
         "event_id": EID, "time": TIME, "fmt": FMT, "price_rub": PRICE, "paid": PAID,
         "exchange": EXCH, "advertiser": {"type": "string"}, "note": NOTE},
         "required": ["event_id"]}},
    {"name": "ad_update",
     "description": (
         "Изменить МОЮ метку: дату, канал, рекламодателя или формат меняю в календаре "
         "(при смене даты или канала снова проверяю конфликт), остальное в учёте. Если "
         "хозяин сам переименовал мою метку, её название не трогаю. Его метки в "
         "календаре не меняю никогда: для них отказ, учёт пиши через ad_note."),
     "inputSchema": {"type": "object", "properties": {
         "event_id": EID, "date": DATE, "channel": CHANNEL,
         "advertiser": {"type": "string"}, "time": TIME, "fmt": FMT, "price_rub": PRICE,
         "paid": PAID, "exchange": EXCH, "note": NOTE},
         "required": ["event_id"]}},
    {"name": "ad_cancel",
     "description": (
         "Удалить из календаря МОЮ метку (только мою; его метки не удаляю). Нужен "
         "confirm=true. В учёте запись остаётся со статусом «отменена»."),
     "inputSchema": {"type": "object", "properties": {
         "event_id": EID, "confirm": {"type": "boolean"}},
         "required": ["event_id", "confirm"]}},
    {"name": "ad_paid",
     "description": (
         "Отметить оплату рекламы (любого события по id): paid=true (по умолчанию) или "
         "false, сумма amount_rub и дата оплаты (по умолчанию сегодня). Календарь не "
         "меняю."),
     "inputSchema": {"type": "object", "properties": {
         "event_id": EID, "paid": PAID,
         "amount_rub": {"type": "number", "description": "Сколько пришло, рублей"},
         "date": DATE},
         "required": ["event_id"]}},
    {"name": "calendar_check",
     "description": (
         "Сверка прямо сейчас: какие мои метки хозяин удалил, перенёс, переименовал или "
         "перекрасил (учёт обновляю, удалённое не восстанавливаю), и его события на 60 "
         "дней вперёд без данных учёта (нет времени, формата или цены)."),
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ledger_summary",
     "description": (
         "Сводка учёта за период (по умолчанию текущий месяц): по каналам и форматам "
         "число реклам, суммы, средние, оплачено и не оплачено; список неоплаченных (без "
         "биржи), рекламы на ближайшие 7 дней и свободные дни каналов на 14 дней. Только "
         "факты; выводы и советы делаешь ты."),
     "inputSchema": {"type": "object", "properties": {
         "from": DATE, "to": DATE, "channel": CHANNEL_FILTER}}},
    {"name": "ad_agenda",
     "description": (
         "Что ближайшее по рекламе на days дней (по умолчанию 7, до 60): по каждой рекламе "
         "дата, кто, канал, моя/его метка, формат, время публикации, биржа, оплата и цена, "
         "когда удалять пост и чего не хватает в учёте. Плюс мои будущие напоминания и их "
         "время: утреннее «сегодня реклама» (с оплатой на завтра и вопросами о времени) и "
         "«пора удалить пост», с отметкой, отправлено ли уже. Ничего не меняет: ни "
         "календарь, ни учёт, ни отметки напоминаний."),
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer", "description": "Сколько дней вперёд смотреть, 1–60",
                  "minimum": 1, "maximum": 60}}}},
]

_MAKERS = {
    "calendar_list": lambda m, a: m.calendar_list(a.get("from"), a.get("to"), a.get("channel")),
    "calendar_free": lambda m, a: m.calendar_free(a.get("channel"), a.get("from"), a.get("to")),
    "ad_add": lambda m, a: m.ad_add(a.get("channel"), a.get("date"), a.get("advertiser"),
                                    time=a.get("time"), fmt=a.get("fmt"),
                                    price_rub=a.get("price_rub"), paid=a.get("paid"),
                                    exchange=a.get("exchange"), note=a.get("note")),
    "ad_note": lambda m, a: m.ad_note(a.get("event_id"), time=a.get("time"), fmt=a.get("fmt"),
                                      price_rub=a.get("price_rub"), paid=a.get("paid"),
                                      exchange=a.get("exchange"),
                                      advertiser=a.get("advertiser"), note=a.get("note")),
    "ad_update": lambda m, a: m.ad_update(a.get("event_id"), date=a.get("date"),
                                          advertiser=a.get("advertiser"),
                                          channel=a.get("channel"), time=a.get("time"),
                                          fmt=a.get("fmt"), price_rub=a.get("price_rub"),
                                          paid=a.get("paid"), exchange=a.get("exchange"),
                                          note=a.get("note")),
    "ad_cancel": lambda m, a: m.ad_cancel(a.get("event_id"), confirm=a.get("confirm")),
    "ad_paid": lambda m, a: m.ad_paid(a.get("event_id"),
                                      paid=a.get("paid") if a.get("paid") is not None else True,
                                      amount_rub=a.get("amount_rub"), date=a.get("date")),
    "calendar_check": lambda m, a: m.calendar_check(),
    "ledger_summary": lambda m, a: m.ledger_summary(a.get("from"), a.get("to"),
                                                    a.get("channel")),
    "ad_agenda": lambda m, a: Reminders(m).agenda(a.get("days", 7)),
}


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, factory=None):
        self._factory = factory or (lambda: AdCalendar(STATE_DIR))
        self._mod = None

    def module(self) -> AdCalendar:
        if self._mod is None:
            self._mod = self._factory()
        return self._mod

    def call(self, name, args) -> dict:
        if name not in _MAKERS:
            return _text(f"нет инструмента {name}", error=True)
        if not isinstance(args, dict):
            args = {}
        try:
            res = _MAKERS[name](self.module(), args)
            return _text(json.dumps(res, ensure_ascii=False, indent=1))
        except CalendarError as e:
            return _text(str(e), error=True)
        except Exception as e:  # noqa: BLE001 — ответ Хизер, а не падение сервера
            return _text(f"внутренняя ошибка модуля: {type(e).__name__}", error=True)

    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ad-calendar", "version": VERSION}}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "ping":
            return {}
        if method == "tools/call":
            return self.call(params.get("name"), params.get("arguments") or {})
        raise KeyError(method)

    def serve(self, stdin=sys.stdin, stdout=sys.stdout) -> None:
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
            if not isinstance(req, dict) or "id" not in req:   # уведомления — без ответа
                continue
            try:
                resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
            except KeyError:
                resp = {"jsonrpc": "2.0", "id": req["id"],
                        "error": {"code": -32601, "message": f"нет метода {req.get('method')}"}}
            except Exception as e:  # noqa: BLE001
                resp = {"jsonrpc": "2.0", "id": req["id"],
                        "error": {"code": -32603, "message": type(e).__name__}}
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    Server().serve()
