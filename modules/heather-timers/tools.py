"""Инструменты heather-timers для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  set_timer    — поставить напоминание себе (через N минут, на ЧЧ:ММ, на дату и время или
                 через N дней);
  list_timers  — активные таймеры (и, по желанию, сработавшие за сутки);
  cancel_timer — отменить таймер по id.

Срабатывание — дело датчика (sensor.py): он присылает событие «таймер: …». Общее состояние —
state/timers.json (flock + атомарная запись).
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

from timers import (MAX_ACTIVE, MAX_DAYS, MAX_PER_HOUR, MAX_WAKE, NOTE_MAX, WAKE_LEAD_SEC, StateError,
                    Store, TimerError, add_timer, cancel_timer, load_config, sanitize, span_text,
                    trunc, wake_confirmed, wake_helper_installed, wake_status, when_text)

PROTOCOL = "2025-06-18"
VERSION = "1.2.0"

TOOLS = [
    {
        "name": "set_timer",
        "description": (
            "Поставить себе напоминание: в срок модуль пришлёт тебе событие «таймер: <заметка>» и "
            "разбудит тебя (через нервную систему, как события других модулей). Срок задай одним "
            "способом: in_minutes (через сколько минут, 1–1440); at_time («ЧЧ:ММ» — ближайшее такое "
            "время; если сегодня оно уже прошло, то завтра); at_date («ГГГГ-ММ-ДД») вместе с "
            f"at_time — точная дата и время, не дальше {MAX_DAYS} дней от сегодня; in_days (через "
            f"сколько дней, целое 1–{MAX_DAYS}) — в то же время суток, что сейчас, или вместе с "
            "at_time в указанное время (in_days: 2, at_time: «10:00» — послезавтра в 10:00). "
            "Время — по местным часам компьютера. note — короткая заметка самой себе, до "
            f"{NOTE_MAX} символов, например «спросить хозяина, как идёт парсер». Это только текст: "
            "модуль ничего по нему не выполняет, а режим тишины и твой дневной лимит остаются в силе. "
            f"Повторяющихся таймеров нет. Лимиты: не больше {MAX_ACTIVE} активных и не больше "
            f"{MAX_PER_HOUR} срабатываний в час. Если компьютер спал или шла запись экрана, "
            "напоминание придёт позже с пометкой «опоздал на N минут»; таймеры хранятся на диске "
            "и переживают перезапуск и выключение. "
            "wake_computer: true — этот таймер разбудит и сам компьютер, если тот спит (сон, "
            "в который его уложили ты или хозяин): за минуту до срока компьютер проснётся сам, и "
            "ты получишь событие вовремя. После этого компьютер остаётся включённым, обратно его "
            "никто не усыпляет — учитывай это. Ставь, когда к сроку нужно что-то сделать или "
            "сказать вовремя, а компьютер может спать: разбудить хозяина утром, если он попросил, "
            "проверка к точному часу. Без wake_computer таймер во сне просто ждёт пробуждения. "
            "В тихие часы будильника (их задаёт хозяин в настройках; какие сейчас — list_timers) "
            f"компьютер не будится: такой таймер не поставится. Не больше {MAX_WAKE} будящих "
            "таймеров. Из выключенного компьютера (не сна) пробуждение не обещаю. "
            "Возвращает id и точное время; про будильник — взведён ли он."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": f"заметка себе, до {NOTE_MAX} символов"},
                "in_minutes": {"type": "number", "minimum": 1, "maximum": 1440,
                               "description": "через сколько минут (1–1440)"},
                "at_time": {"type": "string", "description": "время ЧЧ:ММ по местным часам, например 14:45"},
                "at_date": {"type": "string",
                            "description": f"дата ГГГГ-ММ-ДД, только вместе с at_time; не дальше "
                                           f"{MAX_DAYS} дней от сегодня, например 2026-12-31"},
                "in_days": {"type": "integer", "minimum": 1, "maximum": MAX_DAYS,
                            "description": f"через сколько дней (1–{MAX_DAYS}); с at_time — в это "
                                           "время, без него — в то же время суток, что сейчас"},
                "wake_computer": {"type": "boolean",
                                  "description": "true — разбудить к этому сроку и сам компьютер, "
                                                 "если он спит (не в тихие часы будильника)"},
            },
            "required": ["note"],
        },
    },
    {
        "name": "list_timers",
        "description": (
            "Показать твои активные таймеры: id, когда сработает и заметку. С include_fired=true — "
            "ещё и сработавшие за последние сутки (там полный текст заметок, если в событии он был "
            "обрезан). Ничего не меняет."),
        "inputSchema": {"type": "object", "properties": {
            "include_fired": {"type": "boolean", "description": "добавить сработавшие за сутки"}}},
    },
    {
        "name": "cancel_timer",
        "description": "Отменить активный таймер по id (например «t3»; id дают set_timer и list_timers).",
        "inputSchema": {"type": "object", "properties": {
            "id": {"type": "string", "description": "id таймера, например t3"}}, "required": ["id"]},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


class Server:
    def __init__(self, store: Store | None = None, clock=time.time, config=load_config,
                 wake_installed=wake_helper_installed, wake_confirm=wake_confirmed,
                 wake_state=wake_status):
        self.store = store or Store(clock=clock)
        self.clock = clock
        self.config = config
        self.wake_installed = wake_installed
        self.wake_confirm = wake_confirm
        self.wake_state = wake_state

    def _wake_note(self, due: float) -> str:
        """Что с будильником компьютера для только что поставленного таймера — как есть."""
        got = self.wake_confirm(int(due - WAKE_LEAD_SEC))
        at = datetime.fromtimestamp(due - WAKE_LEAD_SEC).strftime("%H:%M:%S")
        if got == "armed":
            return (f" Будильник компьютера взведён: если он будет спать, проснётся сам в {at} "
                    f"(за минуту до срока) и останется включённым.")
        if got == "deferred":
            return (" Будильник компьютера принят: раньше него на часах стоит другое пробуждение, "
                    "после него системная часть взведёт этот.")
        return (" Таймер поставлен, но подтверждения от системной части будильника пока нет. "
                "Перед каждым сном компьютера она взводит часы ещё раз; проверь через минуту "
                "(list_timers) и, если подтверждения так и нет, скажи хозяину.")

    # ------------------------------------------------------------------ инструменты
    def set_timer(self, args: dict) -> dict:
        now = self.clock()
        t = add_timer(self.store, args.get("note"), args.get("in_minutes"), args.get("at_time"),
                      now=now, cfg=self.config(), at_date=args.get("at_date"),
                      in_days=args.get("in_days"), wake=args.get("wake_computer", False),
                      installed=self.wake_installed)
        when = when_text(t["due"], now, seconds=True)
        exact = datetime.fromtimestamp(t["due"]).strftime("%d.%m.%Y %H:%M:%S")
        exact = "" if exact[:10] in when else f"{exact}, "     # дата уже названа — не повторять
        return _text(f"Таймер {t['id']} поставлен: сработает {when} "
                     f"({exact}через {span_text(t['due'] - now)}). Активных таймеров: "
                     f"{t['active']} из {MAX_ACTIVE}." + (self._wake_note(t["due"]) if t.get("wake") else ""))

    def list_timers(self, args: dict) -> dict:
        now = self.clock()
        try:
            data = self.store.read()
        except StateError:
            return _text("Файл таймеров повреждён; датчик отложит его в state/timers.json.broken "
                         "и начнёт с чистого листа.", True)
        lines = []
        cfg = self.config()
        if not cfg["enabled"]:
            lines.append("Модуль выключен (config.json: \"enabled\": false): таймеры не срабатывают, "
                         "пока его не включат.")
        timers = sorted(data["timers"], key=lambda t: t["due"])
        if timers:
            lines.append(f"Активные таймеры ({len(timers)} из {MAX_ACTIVE}):")
            for t in timers:
                left = t["due"] - now
                when = (f"через {span_text(left)}" if left > 0
                        else "срок прошёл — ждёт отправки (пауза после сна, запись экрана или лимит)")
                mark = " ⏰ разбудит компьютер" if t.get("wake") else ""
                lines.append(f"- {t['id']} — {when_text(t['due'], now)} ({when}){mark}: «{sanitize(t['note'])}»")
        else:
            lines.append("Активных таймеров нет.")
        lines.append(self._wake_summary(cfg, timers, now))
        if args.get("include_fired") is True:
            fired = sorted(data["fired"], key=lambda t: t["fired"], reverse=True)
            fresh = [f for f in fired if 0 <= now - f["fired"] < 24 * 3600]
            if fresh:
                lines.append("Сработавшие за сутки:")
                for f in fresh:
                    lines.append(f"- {f['id']} — срок {when_text(f['due'], now)}, событие "
                                 f"{when_text(f['fired'], now)}: «{sanitize(f['note'])}»")
            else:
                lines.append("За сутки ничего не срабатывало.")
        return _text("\n".join(lines))

    def _wake_summary(self, cfg: dict, timers: list, now: float) -> str:
        """Одна строка про будильник компьютера: можно ли, тихие часы, что взведено."""
        if not cfg.get("wake_enabled", True):
            return "Будильник компьютера: хозяин выключил (wake_computer не поставится)."
        if not self.wake_installed():
            return ("Будильник компьютера: системная часть не установлена (sudo "
                    "scripts/install-wake.sh ставит хозяин) — wake_computer не поставится.")
        quiet = (f"тихие часы {cfg['wake_quiet_from']}–{cfg['wake_quiet_to']}"
                 if cfg["wake_quiet_from"] != cfg["wake_quiet_to"] else "тихих часов нет")
        waking = [t for t in timers if t.get("wake") and t["due"] > now]
        if not waking:
            return f"Будильник компьютера: можно (wake_computer: true), {quiet}; сейчас не взведён."
        state, at = self.wake_state()
        if state in ("armed", "deferred") and at > now:
            how = (f"часы взведены на {when_text(at, now, seconds=True)}" if state == "armed" else
                   "раньше стоит другое пробуждение, после него взведётся наш")
        else:
            how = "подтверждения от системной части нет — скажи хозяину, если так и останется"
        return f"Будильник компьютера: {quiet}; будящих таймеров {len(waking)} из {MAX_WAKE}, {how}."

    def cancel_timer(self, args: dict) -> dict:
        now = self.clock()
        t = cancel_timer(self.store, args.get("id"), now=now)
        return _text(f"Таймер {t['id']} ({when_text(t['due'], now)}) отменён.")

    def call(self, name: str, args: dict) -> dict:
        fn = {"set_timer": self.set_timer, "list_timers": self.list_timers,
              "cancel_timer": self.cancel_timer}.get(name)
        if fn is None:
            return _text(f"Нет инструмента {trunc(sanitize(name), 40)}.", True)
        try:
            return fn(args)
        except TimerError as e:
            return _text(str(e), True)
        except OSError as e:
            return _text(f"Не получилось сохранить таймеры: {trunc(sanitize(e), 200)}", True)

    # ------------------------------------------------------------------ JSON-RPC
    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "heather-timers", "version": VERSION}}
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
            return json.dumps({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "не JSON"}}, ensure_ascii=False)
        if not isinstance(req, dict) or "id" not in req:     # уведомление — без ответа
            return None
        try:
            resp = {"jsonrpc": "2.0", "id": req["id"], "result": self.handle(req)}
        except KeyError:
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32601,
                              "message": f"нет метода {trunc(sanitize(req.get('method')), 60)}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32603, "message": trunc(sanitize(e), 200)}}
        return json.dumps(resp, ensure_ascii=False)


def main() -> None:
    os.umask(0o077)
    server = Server()
    for line in sys.stdin:
        out = server.respond(line)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
