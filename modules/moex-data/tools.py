"""Инструменты moex-data для Хизер — MCP-сервер по stdio (JSON-RPC 2.0, строка = сообщение).

  moex_quote      — цена, изменение за день, объём, статус торгов, 52 недели, просадка;
  moex_candles    — свечи за N дней (день / неделя / месяц) и сводка периода;
  moex_dividends  — история выплат и доходность за 12 месяцев до налога;
  moex_index      — индекс МосБиржи (IMOEX);
  moex_watchlist  — сводка по тикерам из config.json;
  moex_status     — доступен ли ISS, есть ли дивидендный блок, время ответа, кэш.

Только чтение открытого ISS API Мосбиржи и опубликованной дивидендной истории X5.
Список тикеров меняет хозяин в config.json;
инструментами он не меняется. Никаких торговых действий и доступа к счетам.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

import market as mk
from iss import (SOURCE, STATE_DIR, VERSION, Iss, IssError, RateLimiter, age_text,
                 load_config, msk_today, sanitize)

PROTOCOL = "2025-06-18"

_RULES = ("Цифры бери только из ответа инструмента и называй с единицами, датой и указанным "
          "источником; недостающее не додумывай. Это биржевые данные, а не инвестиционный "
          "совет. Передавай только тикер (или название компании) — никаких личных данных хозяина: "
          "количеств бумаг, сумм, ФИО, номеров счетов.")

TOOLS = [
    {
        "name": "moex_quote",
        "description": (
            "Текущая цена акции на основной площадке Мосбиржи (TQBR) из открытого ISS: цена "
            "(последняя сделка, а без сделок — закрытие), изменение за день в ₽ и %, открытие, "
            "максимум, минимум, объём, статус торгов (если биржа закрыта — так и пишет), "
            "«данные на» дату и время МСК, 52-недельный максимум и минимум и просадка от "
            "максимума в %. Открытые данные ISS идут с задержкой около 15 минут; кэш 5 минут. "
            "Неизвестный тикер или опечатка — ошибка и похожие тикеры. " + _RULES),
        "inputSchema": {"type": "object", "properties": {
            "secid": {"type": "string", "description": "тикер латиницей, например SBERP, LKOH, X5"}},
            "required": ["secid"]},
    },
    {
        "name": "moex_candles",
        "description": (
            "Свечи акции (TQBR) за последние days дней: дата, открытие, максимум, минимум, "
            "закрытие, объём — таблицей (не больше 400 строк, по умолчанию все), плюс сводка "
            "периода: минимум, максимум, изменение от открытия первой свечи до закрытия последней "
            "и наибольшая просадка внутри периода по закрытиям. interval: day (дневные), week "
            "(недельные), month (месячные). Без индикаторов и прогнозов. " + _RULES),
        "inputSchema": {"type": "object", "properties": {
            "secid": {"type": "string", "description": "тикер латиницей"},
            "days": {"type": "integer", "minimum": 1, "maximum": mk.DAYS_MAX,
                     "description": "за сколько дней назад, по умолчанию 90"},
            "interval": {"type": "string", "enum": ["day", "week", "month"],
                         "description": "размер свечи, по умолчанию day"},
            "rows": {"type": "integer", "minimum": 1, "maximum": mk.ROWS_MAX,
                     "description": "сколько последних строк показать (1–400), по умолчанию все до 400"}},
            "required": ["secid"]},
    },
    {
        "name": "moex_dividends",
        "description": (
            "История дивидендов акции за years лет (дата закрытия реестра — сумма на "
            "акцию) и дивидендная доходность за последние 12 месяцев до налога: сумма выплат с "
            "прошедшими датами реестра за 12 месяцев / текущая цена. Без прогнозов. Если ISS не "
            "отдаёт ближайшую выплату или дивиденды вовсе (метод ISS изменился), инструмент так и "
            "говорит. Для истории X5 запасной источник — сайт эмитента; свежие решения сверяй "
            "через deep-research, отдельно от рекомендаций совета. Кэш 12 часов. " + _RULES),
        "inputSchema": {"type": "object", "properties": {
            "secid": {"type": "string", "description": "тикер латиницей"},
            "years": {"type": "integer", "minimum": 1, "maximum": 20,
                      "description": "за сколько лет показать выплаты, по умолчанию 3"}},
            "required": ["secid"]},
    },
    {
        "name": "moex_index",
        "description": (
            "Индекс МосБиржи IMOEX из ISS: текущее значение, изменение за день, изменение за "
            "последние days дней (по умолчанию 90), минимум и максимум периода, 52-недельный "
            "диапазон и отставание от максимума. " + _RULES),
        "inputSchema": {"type": "object", "properties": {
            "days": {"type": "integer", "minimum": 1, "maximum": mk.DAYS_MAX,
                     "description": "период для изменения, по умолчанию 90"}}},
    },
    {
        "name": "moex_watchlist",
        "description": (
            "Одна сводка по списку тикеров хозяина из config.json: цена, изменение за день, "
            "просадка от 52-недельного максимума, дивидендная доходность за 12 мес. и дата "
            "последнего реестра. Бумаги, по которым ISS не ответил, помечены ✗, остальные "
            "выводятся. Список меняет только хозяин правкой config.json (там только тикеры, "
            "без количеств и сумм). Первый вызов за день может идти до минуты (лимит запросов "
            "к ISS), дальше — из кэша. " + _RULES),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "moex_status",
        "description": ("Проверка: доступен ли ISS Мосбиржи сейчас и за сколько отвечает, "
                        "отдаёт ли дивиденды для первой бумаги из списка, "
                        "возраст кэша, число запросов, последняя ошибка, замечания к config.json. "
                        "Ничего не меняет."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}


def _int(args: dict, key: str, default: int, lo: int, hi: int) -> int:
    v = args.get(key, default)
    if v is None:
        return default
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise IssError("input", f"{key} — целое число от {lo} до {hi}.")
    return v


class Server:
    def __init__(self, config=load_config, state_dir=None, clock=time.time, mono=time.monotonic,
                 sleep=time.sleep, limiter: RateLimiter | None = None):
        self.config = config
        self.state_dir = state_dir
        self.clock = clock
        self.mono = mono
        self.sleep = sleep
        self.limiter = limiter or RateLimiter(clock=mono, sleep=sleep,
                                              path=Path(state_dir or STATE_DIR) / "rate.json")
        self._iss: Iss | None = None
        self._key = None

    def iss(self, cfg: dict) -> Iss:
        key = (cfg["iss_base"], cfg["proxy"], cfg["timeout_sec"])
        if self._iss is None or key != self._key:
            self._iss = Iss(cfg, self.state_dir, clock=self.clock, mono=self.mono,
                            sleep=self.sleep, limiter=self.limiter)
            self._key = key
        else:
            self._iss.cfg = cfg
        return self._iss

    # ------------------------------------------------------------------ инструменты
    def moex_quote(self, args: dict, cfg: dict) -> dict:
        iss = self.iss(cfg)
        q = mk.get_quote(iss, args.get("secid"))
        today = msk_today(self.clock())
        yr, yr_err = None, None
        try:
            yr = mk.year_range(iss, q["secid"], today, q["high"], q["low"], day=q["trade_date"])
        except IssError as e:
            yr_err = e
        return _text(mk.text_quote(q, yr, yr_err, self.clock()))

    def moex_candles(self, args: dict, cfg: dict) -> dict:
        days = _int(args, "days", 90, 1, mk.DAYS_MAX)
        limit = _int(args, "rows", mk.ROWS_MAX, 1, mk.ROWS_MAX)
        iv = args.get("interval") or "day"
        if iv not in mk.INTERVALS:
            raise IssError("input", "interval — day, week или month.")
        iss = self.iss(cfg)
        q = mk.get_quote(iss, args.get("secid"))
        today = msk_today(self.clock())
        frm = today - timedelta(days=days)
        cs = mk.get_candles(iss, q["secid"], frm, today, mk.INTERVALS[iv], today)
        return _text(mk.text_candles(q["secid"], q["name"], cs, mk.INTERVALS[iv], days, frm, today,
                                     q["currency"], q["decimals"], limit, self.clock()))

    def moex_dividends(self, args: dict, cfg: dict) -> dict:
        years = _int(args, "years", 3, 1, 20)
        iss = self.iss(cfg)
        q = mk.get_quote(iss, args.get("secid"))
        try:
            divs, source = mk.dividend_history(iss, q["secid"])
        except IssError as e:
            return _text(f"{q['secid']}: дивиденды получить не удалось. {e} Историю выплат и "
                         f"{mk.DIV_LATER}.", True)
        return _text(mk.text_dividends(q, divs, years, self.clock(), source))

    def moex_index(self, args: dict, cfg: dict) -> dict:
        days = _int(args, "days", 90, 1, mk.DAYS_MAX)
        iss = self.iss(cfg)
        ix = mk.get_index(iss)
        today = msk_today(self.clock())
        cs, cs_err = [], None
        try:
            cs = mk.get_candles(iss, mk.INDEX_ID, today - timedelta(days=days), today, 24, today,
                                index=True)
        except IssError as e:
            cs_err = e
        yr, yr_err = None, None
        try:
            yr = mk.year_range(iss, mk.INDEX_ID, today, ix["high"], ix["low"], index=True,
                               day=ix["trade_date"])
        except IssError as e:
            yr_err = e
        return _text(mk.text_index(ix, cs, days, yr, yr_err, self.clock(), cs_err))

    def moex_watchlist(self, args: dict, cfg: dict) -> dict:
        text, broken = mk.watchlist(self.iss(cfg), cfg["tickers"], self.clock())
        if cfg["problems"]:
            text += "\nЗамечания к config.json: " + "; ".join(cfg["problems"])
        return _text(text, broken)

    def moex_status(self, args: dict, cfg: dict) -> dict:
        iss = self.iss(cfg)
        lines = []
        t0 = self.mono()
        try:
            r = iss.get("ping", "/engines.json", {"iss.only": "engines"}, use_cache=False, force=True)
            mk.rows(r, "engines", ("name",))
            lines.append(f"ISS Мосбиржи доступен: ответ за {mk.fnum(self.mono() - t0, 2)} с "
                         f"(HTTP {r.code}).")
            ok = True
        except IssError as e:
            lines.append(f"ISS Мосбиржи не отвечает как надо: {e}")
            ok = False
        if ok and cfg["tickers"]:
            secid = cfg["tickers"][0]
            try:
                dividends = mk.get_dividends(iss, secid, use_cache=False)
                lines.append(f"Дивиденды ISS ({secid}, прямая проверка API): "
                             f"блок доступен, записей {len(dividends)}.")
            except IssError as e:
                lines.append(f"Дивиденды ISS ({secid}, прямая проверка API): недоступны ({e}).")
        else:
            lines.append("Дивиденды ISS: проверка пропущена "
                         + ("(список бумаг пуст)." if ok else "(ISS недоступен)."))
        st = iss.cache.stats()
        if st["count"]:
            lines.append(f"Кэш: {st['count']} ответов, самый свежий {age_text(st['newest_age'])} "
                         f"назад, самый старый {age_text(st['oldest_age'])} назад (цены живут 5 мин, "
                         "дивиденды и прошлые свечи — 12 ч).")
        else:
            lines.append("Кэш пуст.")
        lines.append(f"Запросов к ISS с запуска сервера: {iss.requests}.")
        if iss.last_error:
            lines.append(f"Последняя ошибка: {sanitize(iss.last_error, 120)}.")
        lines.append(f"Адрес: {cfg['iss_base']}; прокси: {'есть' if cfg['proxy'] else 'нет (напрямую)'}; "
                     f"таймаут {cfg['timeout_sec']} с; тикеров в списке: {len(cfg['tickers'])}.")
        if cfg["problems"]:
            lines.append("Замечания к config.json: " + "; ".join(cfg["problems"]))
        lines.append(f"Источник: {SOURCE}.")
        return _text("\n".join(lines), not ok)

    def call(self, name: str, args: dict) -> dict:
        fn = {"moex_quote": self.moex_quote, "moex_candles": self.moex_candles,
              "moex_dividends": self.moex_dividends, "moex_index": self.moex_index,
              "moex_watchlist": self.moex_watchlist, "moex_status": self.moex_status}.get(name)
        if fn is None:
            return _text(f"Нет инструмента {sanitize(name, 40)}.", True)
        try:
            return fn(args, self.config())
        except IssError as e:
            return _text(str(e), True)
        except OSError as e:
            return _text(f"Не получилось прочитать или записать state/: {type(e).__name__}", True)
        except Exception as e:  # noqa: BLE001 — ошибка в коде модуля не должна ронять сервер
            return _text(f"Внутренняя ошибка модуля: {sanitize(type(e).__name__, 60)}. "
                         "Цифр нет — не додумывай их.", True)

    # ------------------------------------------------------------------ JSON-RPC
    def handle(self, req: dict):
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            return {"protocolVersion": params.get("protocolVersion") or PROTOCOL,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "moex-data", "version": VERSION}}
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
                    "error": {"code": -32601, "message": f"нет метода {sanitize(req.get('method'), 60)}"}}
        except Exception as e:  # noqa: BLE001
            resp = {"jsonrpc": "2.0", "id": req["id"],
                    "error": {"code": -32603, "message": sanitize(type(e).__name__, 100)}}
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
