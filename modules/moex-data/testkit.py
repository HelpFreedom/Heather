"""Заглушки для тестов: локальный подставной ISS (http на 127.0.0.1), временная state/,
фиксированные часы. Сети, ключей и настоящего iss.moex.com тесты не трогают."""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import tempfile
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

from iss import DEFAULTS, MSK, Iss, RateLimiter

SH = "/engines/stock/markets/shares/boards/TQBR/securities"
IX = "/engines/stock/markets/index/boards/SNDX/securities"

# «Сейчас» в тестах: 18.11.2026 12:00 МСК.
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=MSK).timestamp()
TODAY = date(2026, 11, 18)


def block(columns: list[str], rows: list[list]) -> dict:
    return {"columns": columns, "data": rows}


def from_dicts(columns: list[str], dicts: list[dict]) -> dict:
    return block(columns, [[d.get(c) for c in columns] for d in dicts])


SEC_COLS = ["DECIMALS", "SHORTNAME", "PREVDATE", "SECID", "BOARDID", "CURRENCYID", "PREVPRICE",
            "PREVLEGALCLOSEPRICE", "LOTSIZE"]
# Порядок колонок marketdata намеренно не такой, как у настоящего ISS: разбор идёт по именам.
MD_COLS = ["UPDATETIME", "VOLTODAY", "LAST", "SECID", "TRADINGSTATUS", "HIGH", "LOW", "OPEN",
           "LCLOSEPRICE", "BOARDID", "SYSTIME"]


def sec_row(secid, name, prev, dec=2, prevdate="2026-11-17"):
    return {"SECID": secid, "BOARDID": "TQBR", "SHORTNAME": name, "PREVPRICE": prev,
            "PREVLEGALCLOSEPRICE": prev, "DECIMALS": dec, "PREVDATE": prevdate, "CURRENCYID": "SUR",
            "LOTSIZE": 1}


def md_row(secid, last, high=None, low=None, open_=None, vol=None, status="T", upd="11:45:00",
           lclose=None):
    return {"SECID": secid, "BOARDID": "TQBR", "LAST": last, "HIGH": high, "LOW": low,
            "OPEN": open_, "VOLTODAY": vol, "TRADINGSTATUS": status, "UPDATETIME": upd,
            "LCLOSEPRICE": lclose, "SYSTIME": "2026-11-18 12:00:00"}


def quote_doc(secs: list[dict], mds: list[dict], trade_date="2026-11-18") -> dict:
    return {"securities": from_dicts(SEC_COLS, secs),
            "marketdata": from_dicts(MD_COLS, mds),
            "dataversion": block(["data_version", "seqnum", "trade_date", "trade_session_date"],
                                 [[1, 20261118120000, trade_date, trade_date]])}


CANDLE_COLS = ["open", "close", "high", "low", "value", "volume", "begin", "end"]


def candle(d: str, o, c, h, lo, vol=100):
    return [o, c, h, lo, (c or 0) * vol, vol, f"{d} 00:00:00", f"{d} 23:59:59"]


DIV_COLS = ["secid", "isin", "registryclosedate", "value", "currencyid"]


# ====================================================================== набор данных
def default_data() -> dict:
    """Пути (без /iss) → ответ. Значение: dict (JSON 200), (код, dict|bytes), список таких
    (по очереди, последний повторяется) или функция (query) → (код, тело)."""
    sber_sec = sec_row("SBERP", "Сбербанк-п", 300.0)
    sber_md = md_row("SBERP", 297.0, high=302.0, low=296.0, open_=301.0, vol=1000)
    x5_sec = sec_row("X5", "КЦ ИКС 5", 2371, dec=1)
    x5_md = md_row("X5", None, status="N", upd="23:50:00")          # вне сессии: LAST нет
    lk_sec = sec_row("LKOH", "Лукойл", 6000, dec=1)
    lk_md = md_row("LKOH", 6060, high=6100, low=5990, open_=6000, vol=50)
    year_sber = [candle("2025-11-19", 280, 281, 283, 279), candle("2026-03-10", 321, 325, 330, 320),
                 candle("2026-06-01", 260, 255, 280, 250), candle("2026-11-17", 299, 300, 301, 299)]
    data = {
        f"{SH}/SBERP.json": quote_doc([sber_sec], [sber_md]),
        f"{SH}/X5.json": quote_doc([x5_sec], [x5_md]),
        f"{SH}/LKOH.json": quote_doc([lk_sec], [lk_md]),
        f"{SH}/SBERR.json": quote_doc([], []),
        f"{SH}.json": batch_handler({"SBERP": (sber_sec, sber_md), "X5": (x5_sec, x5_md),
                                     "LKOH": (lk_sec, lk_md)}),
        f"{SH}/SBERP/candles.json": paged_candles({"2025-11-19": year_sber,      # 52 недели
                                                   "*": [candle("2026-11-16", 300, 299, 301, 298),
                                                         candle("2026-11-17", 299, 300, 301, 299),
                                                         candle("2026-11-18", 300, 297, 302, 296)]}),
        f"{SH}/X5/candles.json": paged_candles({"*": [candle("2026-01-12", 3000, 3100, 3200, 2900),
                                                      candle("2026-08-03", 2400, 2380, 2450, 2300)]}),
        f"{SH}/LKOH/candles.json": (500, {"error": "boom"}),
        "/securities/SBERP/dividends.json": {"dividends": block(DIV_COLS, [
            ["SBERP", "RU0009029557", "2024-07-11", 20.0, "RUB"],
            ["SBERP", "RU0009029557", "2025-07-18", 25.0, "RUB"],
            ["SBERP", "RU0009029557", "2026-07-18", 30.0, "RUB"]])},
        "/securities/X5/dividends.json": {"dividends": block(DIV_COLS, [])},
        "/securities/LKOH/dividends.json": {"dividends": block(DIV_COLS, [
            ["LKOH", "RU0009024277", "2026-06-03", 541.0, "RUB"],
            ["LKOH", "RU0009024277", "2026-12-20", 397.0, "RUB"]])},
        "/securities.json": search_handler([
            ["SBER", "Сбербанк", "stock_shares", 1, "TQBR"],
            ["SBERP", "Сбербанк-п", "stock_shares", 1, "TQBR"],
            ["FIXSBER", "Фиксинг МосБиржи SBER", "stock_index_pf", 1, "INPF"],
            ["LKOH", "Лукойл", "stock_shares", 1, "TQBR"],
            ["SU26238RMFS4", "ОФЗ 26238", "stock_bonds", 1, "TQOB"]]),
        f"{IX}/IMOEX.json": {
            "securities": block(["SECID", "NAME", "ANNUALHIGH", "ANNUALLOW"],
                                [["IMOEX", "Индекс МосБиржи", 2912.01, 1898.51]]),
            "marketdata": block(["SECID", "LASTVALUE", "CURRENTVALUE", "OPENVALUE", "HIGH", "LOW",
                                 "UPDATETIME", "TRADEDATE"],
                                [["IMOEX", 2500.0, 2475.0, 2496.0, 2507.0, 2470.0, "11:50:00",
                                  "2026-11-18"]])},
        f"{IX}/IMOEX/candles.json": paged_candles({
            "2025-11-19": [candle("2026-02-02", 2800, 2850, 2900, 2790, 0),
                           candle("2026-07-01", 2300, 2310, 2350, 2200, 0)],
            "*": [candle("2026-08-20", 2400, 2420, 2430, 2390, 0),
                  candle("2026-10-01", 2600, 2580, 2610, 2550, 0),
                  candle("2026-11-18", 2496, 2475, 2507, 2470, 0)]}),
        "/engines.json": {"engines": block(["id", "name", "title"], [[1, "stock", "Фондовый рынок"]])},
    }
    return data


def batch_handler(known: dict):
    def h(q):
        ids = [s for s in q.get("securities", "").split(",") if s]
        secs = [known[s][0] for s in ids if s in known]
        mds = [known[s][1] for s in ids if s in known]
        return 200, quote_doc(secs, mds)
    return h


def search_handler(items: list[list]):
    cols = ["secid", "shortname", "group", "is_traded", "primary_boardid"]

    def h(q):
        needle = q.get("q", "").upper()
        found = [i for i in items if needle in i[0].upper() or needle in i[1].upper()]
        return 200, {"securities": block(cols, found)}
    return h


def paged_candles(by_from: dict, page: int = 500):
    """Свечи по параметру from (ключ «*» — для любого другого), страницами по page строк."""
    def h(q):
        rows = by_from.get(q.get("from"), by_from.get("*", []))
        start = int(q.get("start", "0") or 0)
        return 200, {"candles": block(CANDLE_COLS, rows[start:start + page])}
    return h


# ====================================================================== сервер
class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        fake: FakeIss = self.server.fake          # type: ignore[attr-defined]
        u = urllib.parse.urlsplit(self.path)      # через прокси путь приходит полным адресом
        path = u.path[4:] if u.path.startswith("/iss/") else u.path
        q = dict(urllib.parse.parse_qsl(u.query))
        with fake.lock:
            fake.hits.append((path, q, dict(self.headers)))
        code, body = fake.answer(path, q)
        if code is None:                          # «зависнуть» до таймаута клиента
            time.sleep(fake.hang_sec)
            code, body = 200, {"late": True}
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if not isinstance(body, bytes)
                             else "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass

    def log_message(self, *a):
        pass


class _Srv(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


class FakeIss:
    def __init__(self, data: dict | None = None):
        self.data = data if data is not None else default_data()
        self.hits: list = []
        self.seq: dict[str, int] = {}
        self.lock = threading.Lock()
        self.hang_sec = 2.5
        self.httpd = _Srv(("127.0.0.1", 0), _Handler)
        self.httpd.fake = self
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}/iss"
        self.t = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                  daemon=True)
        self.t.start()

    def answer(self, path: str, q: dict):
        spec = self.data.get(path)
        if spec is None:
            return 404, {"error": "not found"}
        if isinstance(spec, list):
            with self.lock:
                n = self.seq.get(path, 0)
                self.seq[path] = n + 1
            spec = spec[min(n, len(spec) - 1)]
        if callable(spec):
            return spec(q)
        if spec == "hang":
            return None, None
        if isinstance(spec, tuple):
            return spec
        return 200, spec

    def count(self, path: str | None = None) -> int:
        with self.lock:
            return sum(1 for p, _, _ in self.hits if path is None or p == path)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Clock:
    """Подменные часы: стена (time.time) и монотонные; sleep сдвигает оба."""

    def __init__(self, now: float = NOW):
        self.now = now
        self.m = 1000.0
        self.slept: list[float] = []

    def time(self):
        return self.now

    def mono(self):
        return self.m

    def sleep(self, s):
        self.slept.append(s)
        self.now += s
        self.m += s

    def advance(self, s):
        self.now += s
        self.m += s


class Env:
    def __init__(self, data: dict | None = None):
        self.root = Path(tempfile.mkdtemp(prefix="moex-test-", dir="/tmp"))
        self.state = self.root / "state"
        self.fake = FakeIss(data)
        self.clock = Clock()
        self.cfg = dict(DEFAULTS)
        self.cfg.update({"iss_base": self.fake.base, "proxy": "", "timeout_sec": 2,
                         "tickers": ["SBERP", "X5", "ZZZZ", "LKOH"], "problems": []})

    def limiter(self, min_interval=0.0, per_minute=0):
        return RateLimiter(clock=self.clock.mono, sleep=self.clock.sleep,
                           min_interval=min_interval, per_minute=per_minute)

    def iss(self, cfg: dict | None = None, limiter=None) -> Iss:
        return Iss(cfg or self.cfg, self.state, clock=self.clock.time, mono=time.monotonic,
                   limiter=limiter or self.limiter())

    def cleanup(self):
        self.fake.close()
        shutil.rmtree(self.root, ignore_errors=True)


def days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()
