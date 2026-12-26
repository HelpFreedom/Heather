"""Данные Мосбиржи: разбор ответов ISS по блоку columns, расчёты и тексты ответов.

Котировки берутся из ISS. Для истории дивидендов X5 есть запасной источник на сайте эмитента.
Недоступные данные помечаются явно. Форма ответа ISS:
{"блок": {"columns": [...], "data": [[...], ...]}, ...} — значения берутся по имени колонки.
"""

from __future__ import annotations

import difflib
import re
from datetime import date, timedelta

from iss import (SOURCE, TTL_PRICE, TTL_REF, Iss, IssError, IssUnexpected, age_text,
                 msk_now, msk_today, sanitize, valid_secid)
import x5_dividends

SHARES = "/engines/stock/markets/shares/boards/TQBR/securities"
INDEX = "/engines/stock/markets/index/boards/SNDX/securities"
INDEX_ID = "IMOEX"
INTERVALS = {"day": 24, "week": 7, "month": 31}
INTERVAL_RU = {24: "дневные", 7: "недельные", 31: "месячные"}
CANDLE_PAGES_MAX = 40
ROWS_MAX = 400
DAYS_MAX = 3650
SEARCH_MAX = 40
SUGGEST_MAX = 5
NOT_ADVICE = "Это биржевые данные, а не инвестиционный совет."
DELAY_NOTE = "открытые данные ISS обычно идут с задержкой около 15 минут"
DIV_LATER = "ближайшие решения смотри через deep-research"


# ====================================================================== разбор
def rows(resp, name: str, required: tuple = ()) -> list[dict]:
    """Строки блока как словари {колонка: значение}. Нет блока или колонок — IssUnexpected."""
    data = resp.data
    b = data.get(name) if isinstance(data, dict) else None
    if not isinstance(b, dict) or not isinstance(b.get("columns"), list) \
            or not isinstance(b.get("data"), list):
        got = ", ".join(sanitize(k, 30) for k in list(data)[:6]) if isinstance(data, dict) else ""
        raise IssUnexpected(resp.method, resp.code,
                            f"нет блока {name} (пришли блоки: {got or 'никаких'})")
    cols = b["columns"]
    if not all(isinstance(c, str) for c in cols):
        raise IssUnexpected(resp.method, resp.code, f"в блоке {name} странные columns")
    missing = [c for c in required if c not in cols]
    if missing:
        raise IssUnexpected(resp.method, resp.code,
                            f"в блоке {name} нет колонок {', '.join(missing)}")
    out = []
    for row in b["data"]:
        if not isinstance(row, list) or len(row) != len(cols):
            raise IssUnexpected(resp.method, resp.code,
                                f"строка блока {name} не совпадает с columns")
        out.append(dict(zip(cols, row)))
    return out


def has_block(resp, name: str) -> bool:
    return isinstance(resp.data, dict) and name in resp.data


def num(v) -> float | None:
    """Число из ячейки ISS или None (null, пусто, мусор)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        try:
            f = float(v.strip().replace(",", "."))
        except ValueError:
            return None
    else:
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def pos(v) -> float | None:
    """Цена или значение: только положительное число (0 и null у ISS — «нет данных»)."""
    f = num(v)
    return f if f is not None and f > 0 else None


def pdate(v) -> date | None:
    if not isinstance(v, str):
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", v.strip())
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def ptime(v) -> str | None:
    if isinstance(v, str) and re.match(r"^\d{2}:\d{2}(:\d{2})?$", v.strip()):
        return v.strip()
    return None


# ====================================================================== расчёты
def change(last, prev):
    """(изменение в единицах, в %) или (None, None)."""
    if last is None or prev is None or prev == 0:
        return None, None
    return last - prev, (last - prev) / prev * 100.0


def drawdown(price, high):
    """Просадка цены от максимума, % (0 или меньше)."""
    if price is None or high is None or high <= 0:
        return None
    return (price - high) / high * 100.0


def max_drawdown(candles: list[dict]):
    """Наибольшее падение закрытия от предыдущего пика внутри ряда: (%, дата пика, дата дна)."""
    peak = None
    best = (0.0, None, None)
    for c in candles:
        if c["close"] is None:
            continue
        if peak is None or c["close"] > peak["close"]:
            peak = c
            continue
        dd = (c["close"] - peak["close"]) / peak["close"] * 100.0 if peak["close"] > 0 else 0.0
        if dd < best[0]:
            best = (dd, peak["date"], c["date"])
    return best


def summarize(candles: list[dict]) -> dict | None:
    """Минимум, максимум, изменение (открытие первой → закрытие последней), макс. просадка."""
    cs = [c for c in candles if c["close"] is not None]
    if not cs:
        return None
    hi = max((c for c in cs if c["high"] is not None), key=lambda c: c["high"], default=None)
    lo = min((c for c in cs if c["low"] is not None), key=lambda c: c["low"], default=None)
    first, last = cs[0], cs[-1]
    base = first["open"] if first["open"] is not None else first["close"]
    ch_abs, ch_pct = change(last["close"], base)
    mdd = max_drawdown(cs)
    return {"high": hi["high"] if hi else None, "high_date": hi["date"] if hi else None,
            "low": lo["low"] if lo else None, "low_date": lo["date"] if lo else None,
            "first_date": first["date"], "last_date": last["date"], "base": base,
            "last": last["close"], "change_abs": ch_abs, "change_pct": ch_pct,
            "mdd": mdd[0], "mdd_peak": mdd[1], "mdd_trough": mdd[2], "count": len(cs)}


def year_ago(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:                       # 29 февраля
        return d.replace(year=d.year - 1, day=28)


def div_yield(divs: list[dict], price, today: date) -> dict:
    """Дивидендная доходность за 12 месяцев до налога: сумма выплат в рублях с датой закрытия
    реестра в (сегодня − 1 год; сегодня] / текущая цена. Будущие даты не считаются."""
    start = year_ago(today)
    window = [d for d in divs if d["date"] is not None and start < d["date"] <= today]
    rub = [d for d in window if d["rub"] and d["value"] is not None]
    other = [d for d in window if d not in rub]
    total = sum(d["value"] for d in rub)
    pct = total / price * 100.0 if price and price > 0 else None
    past = [d for d in divs if d["date"] is not None and d["date"] <= today and d["value"] is not None]
    future = [d for d in divs if d["date"] is not None and d["date"] > today]
    return {"start": start, "sum": total, "pct": pct, "count": len(rub), "skipped": len(other),
            "last": past[-1] if past else None, "future": future}


# ====================================================================== форматы
def fnum(x, dec: int = 2) -> str:
    dec = max(0, min(int(dec), 6))
    s = f"{abs(x):,.{dec}f}".replace(",", " ").replace(".", ",")
    neg = x < 0 and float(f"{abs(x):.{dec}f}") != 0
    return ("-" if neg else "") + s


def signed(x, dec: int = 2) -> str:
    s = fnum(x, dec)
    return ("+" + s) if not s.startswith("-") and float(f"{x:.{max(0, min(dec, 6))}f}") != 0 else s


def fval(x, maxdec: int = 4) -> str:
    """Сумма дивиденда: до 4 знаков, без лишних нулей, но не меньше 2."""
    s = f"{x:.{maxdec}f}".rstrip("0")
    dec = max(2, len(s.split(".")[1]) if "." in s else 0)
    return fnum(x, dec)


def pct(x) -> str:
    return signed(x, 2) + " %"


def fdate(d: date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def cur_sign(code) -> str:
    if code in (None, "", "SUR", "RUB", "RUR"):
        return "₽"
    return sanitize(code, 6)


def short_error(e: IssError) -> str:
    if e.kind == "unavailable":
        return "ISS недоступен"
    if e.kind == "timeout":
        return "ISS не ответил вовремя"
    if e.kind == "http":
        return f"ISS ответил кодом {e.code}"
    if e.kind == "unexpected":
        return f"ISS ответил неожиданно ({e.method})"
    if e.kind == "rate":
        return "лимит запросов"
    return sanitize(str(e), 80)


# ====================================================================== ввод
_PRIVATE_RE = re.compile(r"\d{5,}|@")


def clean_query(text) -> str:
    """Тикер или название для поиска. Личное (номера, почта) в ISS не уходит."""
    if not isinstance(text, str) or not text.strip():
        raise IssError("input", "Нужен тикер бумаги, например SBERP или LKOH.")
    s = sanitize(text, 0)
    if len(s) > SEARCH_MAX or _PRIVATE_RE.search(s.replace(" ", "")):
        raise IssError("input", "Передай только тикер или название компании (до 40 знаков, без "
                                "номеров, сумм и личных данных).")
    return s


# ====================================================================== поиск похожих
def suggest(iss: Iss, text: str) -> list[tuple[str, str]]:
    """Похожие акции из /securities.json?q=… (только основная площадка TQBR)."""
    q = text.strip()
    tries = [q]
    if len(q) >= 4:
        tries.append(q[:3])
    found: dict[str, str] = {}
    for t in tries:
        if len(t) < 3:
            continue
        r = iss.get("search", "/securities.json", {"q": t, "limit": 100, "is_trading": 1}, TTL_REF)
        for row in rows(r, "securities", ("secid",)):
            sid = row.get("secid")
            if not isinstance(sid, str) or not valid_secid(sid):
                continue
            board = row.get("primary_boardid")
            group = row.get("group")
            if board is not None or "primary_boardid" in row:
                if board != "TQBR":
                    continue
            elif group not in (None, "stock_shares", "stock_dr"):
                continue
            found[sid] = sanitize(row.get("shortname") or row.get("name") or "", 40)
        if found:
            break
    up = q.upper()

    def score(item):
        sid, name = item
        return max(difflib.SequenceMatcher(None, up, sid).ratio(),
                   difflib.SequenceMatcher(None, up, name.upper()).ratio() if name else 0.0)

    return sorted(found.items(), key=lambda it: (-score(it), it[0]))[:SUGGEST_MAX]


def unknown(iss: Iss, text: str, is_ticker: bool) -> IssError:
    try:
        sug = suggest(iss, text)
        tail = ("Похожие на TQBR: " + ", ".join(f"{s} ({n})" if n else s for s, n in sug) + "."
                if sug else "Похожих акций ISS не нашёл.")
    except IssError as e:
        tail = f"Подсказки не получились: {short_error(e)}."
    head = (f"Тикера «{sanitize(text, 20)}» нет среди акций основной площадки TQBR (по ISS Мосбиржи)."
            if is_ticker else f"«{sanitize(text, 40)}» — не тикер.")
    return IssError("unknown_secid", f"{head} {tail} Проверь написание: тикер латиницей, "
                                     "например SBERP, LKOH.")


_NAME_RE = re.compile(r"^[^\W\d_]+(?:[ .\-«»\"'][^\W\d_]*)*$")


def resolve(text) -> tuple[str, bool]:
    """(тикер, True) или (название для поиска, False). Название — только буквы, пробелы, точки,
    дефисы и кавычки: цифры (количества, суммы, номера) в поиск ISS не уходят."""
    s = clean_query(text).strip("«»\"' ")
    if not s:
        raise IssError("input", "Нужен тикер бумаги, например SBERP или LKOH.")
    up = s.upper()
    if valid_secid(up):
        return up, True
    if not _NAME_RE.match(s):
        raise IssError("input", "Передай только тикер латиницей (например SBERP) или название "
                                "компании буквами — без чисел, количеств, сумм и личных данных.")
    return s, False


# ====================================================================== котировки
def parse_quote(resp, secid: str) -> dict | None:
    sec = [r for r in rows(resp, "securities", ("SECID",)) if r.get("SECID") == secid]
    if not sec:
        return None
    s = sec[0]
    md_all = rows(resp, "marketdata")
    if md_all and "SECID" in md_all[0]:
        md_all = [r for r in md_all if r.get("SECID") == secid]
    m = md_all[0] if md_all else {}
    trade_date = None
    if has_block(resp, "dataversion"):
        dv = rows(resp, "dataversion")
        if dv:
            trade_date = pdate(dv[0].get("trade_date"))
    if trade_date is None:
        trade_date = pdate(m.get("SYSTIME"))
    dec = s.get("DECIMALS")
    dec = int(dec) if isinstance(dec, int) and not isinstance(dec, bool) and 0 <= dec <= 6 else 2
    prev = pos(s.get("PREVPRICE"))
    if prev is None:
        prev = pos(s.get("PREVLEGALCLOSEPRICE"))
    last = pos(m.get("LAST"))
    lclose = pos(m.get("LCLOSEPRICE"))
    status_raw = m.get("TRADINGSTATUS") if isinstance(m.get("TRADINGSTATUS"), str) else None
    if last is not None:
        price, kind = last, "последняя сделка"
    elif lclose is not None:
        price, kind = lclose, "официальная цена закрытия дня"
    elif prev is not None:
        price, kind = prev, "закрытие прошлой сессии"
    else:
        price, kind = None, None
    ch_abs, ch_pct = change(last, prev)
    return {
        "secid": secid, "name": sanitize(s.get("SHORTNAME") or s.get("SECNAME") or "", 40),
        "decimals": dec, "currency": cur_sign(s.get("CURRENCYID") or s.get("FACEUNIT")),
        "price": price, "price_kind": kind, "last": last, "prev": prev,
        "prev_date": pdate(s.get("PREVDATE")), "change_abs": ch_abs, "change_pct": ch_pct,
        "open": pos(m.get("OPEN")), "high": pos(m.get("HIGH")), "low": pos(m.get("LOW")),
        "volume": num(m.get("VOLTODAY")), "update_time": ptime(m.get("UPDATETIME")),
        "status_raw": status_raw, "trade_date": trade_date, "ts": resp.ts, "cached": resp.cached,
    }


def get_quote(iss: Iss, text) -> dict:
    sid, is_ticker = resolve(text)
    if not is_ticker:
        raise unknown(iss, sid, False)
    r = iss.get("quote", f"{SHARES}/{sid}.json",
                {"iss.only": "securities,marketdata,dataversion"}, TTL_PRICE)
    q = parse_quote(r, sid)
    if q is None:
        raise unknown(iss, sid, True)
    return q


def get_quotes(iss: Iss, secids: list[str]) -> dict[str, dict]:
    """Котировки пачкой одним запросом (?securities=A,B,C). Чего нет в ответе — нет в словаре."""
    if not secids:
        return {}
    r = iss.get("quote_batch", f"{SHARES}.json",
                {"securities": ",".join(secids), "iss.only": "securities,marketdata,dataversion"},
                TTL_PRICE)
    out = {}
    for sid in secids:
        q = parse_quote(r, sid)
        if q is not None:
            out[sid] = q
    return out


# ====================================================================== свечи
def get_candles(iss: Iss, secid: str, frm: date, till: date, interval: int, today: date,
                index: bool = False) -> list[dict]:
    """Свечи ISS постранично (start=…), по возрастанию даты, без повторов."""
    base = INDEX if index else SHARES
    method = "index_candles" if index else "candles"
    ttl = TTL_REF if till < today else TTL_PRICE
    seen: dict[str, dict] = {}
    start = 0
    for _ in range(CANDLE_PAGES_MAX):
        r = iss.get(method, f"{base}/{secid}/candles.json",
                    {"interval": interval, "from": frm.isoformat(), "till": till.isoformat(),
                     "start": start}, ttl)
        page = rows(r, "candles", ("open", "close", "high", "low", "begin"))
        if not page:
            break
        new = 0
        for row in page:
            key = row.get("begin")
            d = pdate(key)
            if d is None:
                raise IssUnexpected(method, r.code, "у свечи нет даты begin")
            if key not in seen:
                new += 1
            seen[key] = {"date": d, "end": pdate(row.get("end")), "open": pos(row.get("open")),
                         "close": pos(row.get("close")), "high": pos(row.get("high")),
                         "low": pos(row.get("low")), "volume": num(row.get("volume")),
                         "value": num(row.get("value"))}
        if new == 0:                         # ISS не сдвинул страницу — данные были бы неполными
            raise IssUnexpected(method, r.code, "постраничный вывод свечей не сдвигается (start)")
        start += len(page)
    else:
        raise IssUnexpected(method, None, f"свечей больше {CANDLE_PAGES_MAX} страниц")
    return [seen[k] for k in sorted(seen)]


def year_range(iss: Iss, secid: str, today: date, today_high=None, today_low=None,
               index: bool = False, day: date | None = None) -> dict:
    """52 недели: дневные свечи за 364 дня до вчера (кэш 12 ч) + максимум/минимум текущей
    сессии из котировки (day — её дата торгов, по умолчанию сегодня)."""
    day = day or today
    frm = today - timedelta(days=364)
    cs = get_candles(iss, secid, frm, today - timedelta(days=1), 24, today, index)
    highs = [(c["high"], c["date"]) for c in cs if c["high"] is not None]
    lows = [(c["low"], c["date"]) for c in cs if c["low"] is not None]
    if today_high is not None:
        highs.append((today_high, day))
    if today_low is not None:
        lows.append((today_low, day))
    if not highs or not lows:
        return {"from": frm, "high": None, "low": None}
    hi = max(highs, key=lambda x: (x[0], x[1]))
    lo = min(lows, key=lambda x: (x[0], -x[1].toordinal()))
    return {"from": frm, "high": hi[0], "high_date": hi[1], "low": lo[0], "low_date": lo[1]}


# ====================================================================== дивиденды
def get_dividends(iss: Iss, secid: str, *, use_cache: bool = True) -> list[dict]:
    def dividend_rows(resp) -> list[dict]:
        entries = rows(resp, "dividends", ("registryclosedate", "value"))
        matching = [row for row in entries if row.get("secid") in (None, secid)]
        if entries and not matching:
            raise IssUnexpected(resp.method, resp.code, "блок dividends относится к другой бумаге")
        return matching

    r = iss.get("dividends", f"/securities/{secid}/dividends.json", None, TTL_REF,
                use_cache=use_cache, validate=dividend_rows)
    out = []
    for row in dividend_rows(r):
        cur = row.get("currencyid")
        out.append({"date": pdate(row.get("registryclosedate")), "value": num(row.get("value")),
                    "currency": cur_sign(cur), "rub": cur in (None, "", "SUR", "RUB", "RUR")})
    out.sort(key=lambda d: (d["date"] is None, d["date"] or date.min))
    return out


def dividend_history(iss: Iss, secid: str) -> tuple[list[dict], str]:
    try:
        return get_dividends(iss, secid), SOURCE
    except IssError as e:
        if secid != "X5":
            raise
        try:
            return x5_dividends.get_history(iss.cache, min(12, iss.cfg["timeout_sec"])), x5_dividends.SOURCE
        except (OSError, ValueError) as fallback:
            raise IssError("dividends", f"{e} Дивидендная история X5 недоступна "
                           f"({type(fallback).__name__}).", "dividends") from fallback


# ====================================================================== индекс
def get_index(iss: Iss) -> dict:
    r = iss.get("index", f"{INDEX}/{INDEX_ID}.json",
                {"iss.only": "securities,marketdata,dataversion"}, TTL_PRICE)
    sec = [x for x in rows(r, "securities", ("SECID",)) if x.get("SECID") == INDEX_ID]
    if not sec:
        raise IssUnexpected("index", r.code, "в ответе нет IMOEX")
    md = [x for x in rows(r, "marketdata") if x.get("SECID", INDEX_ID) == INDEX_ID]
    m = md[0] if md else {}
    cur = pos(m.get("CURRENTVALUE"))
    prev = pos(m.get("LASTVALUE"))
    trade_date = pdate(m.get("TRADEDATE"))
    if trade_date is None and has_block(r, "dataversion"):
        dv = rows(r, "dataversion")
        trade_date = pdate(dv[0].get("trade_date")) if dv else None
    value, kind = (cur, "текущее") if cur is not None else (prev, "последнее закрытие")
    ch_abs, ch_pct = change(cur, prev)
    return {"value": value, "kind": kind, "prev": prev, "change_abs": ch_abs,
            "change_pct": ch_pct, "high": pos(m.get("HIGH")), "low": pos(m.get("LOW")),
            "update_time": ptime(m.get("UPDATETIME")), "trade_date": trade_date,
            "annual_high": pos(sec[0].get("ANNUALHIGH")), "annual_low": pos(sec[0].get("ANNUALLOW")),
            "ts": r.ts, "cached": r.cached}


# ====================================================================== тексты
def _got(ts: float, cached: bool, now: float) -> str:
    t = msk_now(ts).strftime("%H:%M")
    return f"Получено из ISS в {t} МСК" + (f" (кэш, {age_text(now - ts)} назад)." if cached else ".")


def _session(trade_date, today: date) -> str:
    return "Сегодня: " if trade_date in (None, today) else f"Сессия {fdate(trade_date)}: "


def _data_at(trade_date, update_time, today: date) -> str:
    when = fdate(trade_date) if trade_date else "дата не указана"
    if update_time:
        when += f" {update_time} МСК"
    note = ""
    if trade_date and trade_date < today:
        note = " — сегодня торгов ещё не было"
    return f"Данные на: {when}{note}; {DELAY_NOTE}."


def text_quote(q: dict, yr: dict | None, yr_err: IssError | None, now: float) -> str:
    today = msk_today(now)
    dec, cur = q["decimals"], q["currency"]
    money = lambda x: f"{fnum(x, dec)} {cur}"            # noqa: E731
    out = [f"{q['secid']} — {q['name'] or 'без названия'} (TQBR, {SOURCE})"]
    st = q["status_raw"]
    if st != "T":
        out.append(f"Биржа сейчас закрыта или торги бумагой не идут (статус ISS: "
                   f"{sanitize(st or 'не указан', 10)}): цифры — на момент последних торгов.")
    else:
        out.append("Торги: идут.")
    if q["price"] is None:
        out.append("Цена: ISS не дал ни одной цены (нет ни сделки, ни закрытия).")
    else:
        when = f", {q['update_time']} МСК" if q["last"] is not None and q["update_time"] else ""
        if q["price_kind"] == "закрытие прошлой сессии" and q["prev_date"]:
            when = f", {fdate(q['prev_date'])}"
        out.append(f"Цена: {money(q['price'])} ({q['price_kind']}{when}).")
    if q["change_abs"] is not None:
        out.append(f"За день: {signed(q['change_abs'], dec)} {cur} ({pct(q['change_pct'])}) "
                   f"к закрытию прошлой сессии {money(q['prev'])}"
                   f"{' (' + fdate(q['prev_date']) + ')' if q['prev_date'] else ''}.")
    else:
        out.append("За день: изменения нет в данных — сегодня ещё не было сделок"
                   + (f" (закрытие прошлой сессии {money(q['prev'])})." if q["prev"] is not None else "."))
    day = []
    for label, key in (("открытие", "open"), ("максимум", "high"), ("минимум", "low")):
        if q[key] is not None:
            day.append(f"{label} {money(q[key])}")
    if q["volume"] is not None:
        day.append(f"объём {fnum(q['volume'], 0)} шт")
    if day:
        out.append(_session(q["trade_date"], today) + ", ".join(day) + ".")
    out.append(_data_at(q["trade_date"], q["update_time"], today))
    if yr_err is not None:
        out.append(f"52 недели: не получилось — {short_error(yr_err)}.")
    elif yr is None or yr.get("high") is None:
        out.append("52 недели: в ISS нет свечей за год.")
    else:
        dd = drawdown(q["price"], yr["high"])
        out.append(f"52 недели (с {fdate(yr['from'])}, дневные свечи): максимум {money(yr['high'])} "
                   f"({fdate(yr['high_date'])}), минимум {money(yr['low'])} ({fdate(yr['low_date'])}).")
        if dd is not None:
            out.append(f"Просадка от 52-недельного максимума: {pct(dd)}.")
    out.append(_got(q["ts"], q["cached"], now))
    out.append(f"Источник: {SOURCE}. {NOT_ADVICE}")
    return "\n".join(out)


def text_candles(secid: str, name: str, cs: list[dict], interval: int, days: int, frm: date,
                 till: date, cur: str, dec: int, limit: int, now: float, index: bool = False) -> str:
    today = msk_today(now)
    unit = "п." if index else cur
    head = (f"{secid}{' — ' + name if name else ''}: {INTERVAL_RU[interval]} свечи за {days} дн. "
            f"({fdate(frm)}–{fdate(till)}), {SOURCE}; цены в {unit}"
            + (", объём в штуках" if not index else "") + ".")
    if not cs:
        return head + "\nСвечей за этот период в ISS нет (торгов не было).\n" + NOT_ADVICE
    shown = cs[-limit:]
    out = [head]
    if len(cs) > len(shown):
        out.append(f"Показаны последние {len(shown)} из {len(cs)} (сводка — по всем); для длинного "
                   "периода удобнее interval week или month.")
    out.append("дата | откр | макс | мин | закр" + ("" if index else " | объём"))
    partial = False
    for c in shown:
        f = lambda x: fnum(x, dec) if x is not None else "—"    # noqa: E731
        mark = ""
        if c["end"] is not None and c["end"] >= today:
            mark, partial = "*", True
        line = f"{fdate(c['date'])}{mark} | {f(c['open'])} | {f(c['high'])} | {f(c['low'])} | {f(c['close'])}"
        if not index:
            line += f" | {fnum(c['volume'], 0) if c['volume'] is not None else '—'}"
        out.append(line)
    if partial:
        out.append("* — свеча ещё не закрыта (идёт текущий период).")
    s = summarize(cs)
    if s:
        parts = []
        if s["low"] is not None:
            parts.append(f"минимум {fnum(s['low'], dec)} {unit} ({fdate(s['low_date'])})")
        if s["high"] is not None:
            parts.append(f"максимум {fnum(s['high'], dec)} {unit} ({fdate(s['high_date'])})")
        if s["change_abs"] is not None:
            parts.append(f"изменение {signed(s['change_abs'], dec)} {unit} ({pct(s['change_pct'])}) "
                         f"от открытия {fdate(s['first_date'])} до закрытия {fdate(s['last_date'])}")
        if s["mdd_peak"] is not None:
            parts.append(f"макс. просадка внутри периода {pct(s['mdd'])} (по закрытиям, с пика "
                         f"{fdate(s['mdd_peak'])} до {fdate(s['mdd_trough'])})")
        else:
            parts.append("просадок внутри периода не было (по закрытиям)")
        out.append("Сводка за период: " + "; ".join(parts) + ".")
    out.append(f"Источник: {SOURCE}. {NOT_ADVICE}")
    return "\n".join(out)


def text_dividends(q: dict, divs: list[dict], years: int, now: float, source: str = SOURCE) -> str:
    today = msk_today(now)
    since = today - timedelta(days=round(365.25 * years))
    shown = [d for d in divs if d["date"] is not None and d["date"] >= since]
    out = [f"{q['secid']} — {q['name'] or 'без названия'}: дивиденды за {years} г. "
           f"(дата закрытия реестра — сумма на акцию). Источник: {source}."]
    if shown:
        for d in shown:
            val = f"{fval(d['value'])} {d['currency']}" if d["value"] is not None else "сумма не указана"
            fut = " (дата реестра впереди)" if d["date"] > today else ""
            out.append(f"- {fdate(d['date'])} — {val}{fut}")
    else:
        out.append(f"- за {years} г. выплат в ISS нет." if source == SOURCE else
                   f"- за {years} г. в опубликованной истории эмитента записей нет.")
    y = div_yield(divs, q["price"], today)
    if q["price"] is None:
        out.append("Доходность за 12 мес.: не посчитать — ISS не дал цену.")
    else:
        base = f"цена {fnum(q['price'], q['decimals'])} {q['currency']} ({q['price_kind']})"
        if y["count"]:
            out.append(f"Дивидендная доходность за 12 мес. (до налога): {fnum(y['pct'], 2)} % = "
                       f"{fval(y['sum'])} ₽ (выплат: {y['count']}, реестры с {fdate(y['start'] + timedelta(days=1))} "
                       f"по {fdate(today)}) / {base}. Только прошедшие даты реестра, без прогнозов.")
        else:
            period = f"с {fdate(y['start'] + timedelta(days=1))} по {fdate(today)}"
            if source == SOURCE:
                out.append(f"Дивидендная доходность за 12 мес. (до налога): 0 % — выплат с "
                           f"датой реестра {period} в ISS нет.")
            else:
                out.append(f"Дивидендная доходность за 12 мес.: нет данных о реестрах {period} "
                           "в опубликованной истории эмитента.")
        if y["skipped"]:
            out.append(f"Не в рублях или без суммы, в расчёт не вошли: {y['skipped']}.")
    if y["future"]:
        out.append("Объявленные выплаты с будущей датой реестра в доходность не входят. "
                   "Свежие решения всё равно лучше сверить через deep-research.")
    elif source == SOURCE:
        out.append(f"Ближайших (будущих) выплат ISS не отдаёт — {DIV_LATER}.")
    if source == SOURCE:
        out.append(f"Источник: {SOURCE}. {NOT_ADVICE}")
    else:
        out.append(f"История X5 отражает даты реестров. {DIV_LATER.capitalize()}. "
                   f"Котировка: {SOURCE}. {NOT_ADVICE}")
    return "\n".join(out)


def text_index(ix: dict, cs: list[dict], days: int, yr: dict | None, yr_err, now: float,
               cs_err: IssError | None = None) -> str:
    today = msk_today(now)
    out = [f"Индекс МосБиржи (IMOEX), {SOURCE}."]
    if ix["value"] is None:
        out.append("Значение: ISS не дал значения индекса.")
    else:
        when = f", {ix['update_time']} МСК" if ix["update_time"] else ""
        out.append(f"Значение: {fnum(ix['value'])} п. ({ix['kind']}{when}).")
    if ix["change_abs"] is not None:
        out.append(f"За день: {signed(ix['change_abs'])} п. ({pct(ix['change_pct'])}) к закрытию "
                   f"прошлой сессии {fnum(ix['prev'])} п.")
    else:
        out.append("За день: изменения нет в данных (торги ещё не начались или уже закрыты).")
    if ix["high"] is not None and ix["low"] is not None:
        out.append(f"{_session(ix['trade_date'], today)}максимум {fnum(ix['high'])} п., "
                   f"минимум {fnum(ix['low'])} п.")
    out.append(_data_at(ix["trade_date"], ix["update_time"], today))
    s = summarize(cs)
    if s and s["change_abs"] is not None:
        out.append(f"За {days} дн.: {signed(s['change_abs'])} п. ({pct(s['change_pct'])}) от открытия "
                   f"{fdate(s['first_date'])} ({fnum(s['base'])}) до закрытия {fdate(s['last_date'])} "
                   f"({fnum(s['last'])}); минимум периода {fnum(s['low'])} п. ({fdate(s['low_date'])}), "
                   f"максимум {fnum(s['high'])} п. ({fdate(s['high_date'])}).")
    elif cs_err is not None:
        out.append(f"За {days} дн.: не получилось — {short_error(cs_err)}.")
    else:
        out.append(f"За {days} дн.: свечей в ISS нет.")
    if yr and yr.get("high") is not None:
        dd = drawdown(ix["value"], yr["high"])
        out.append(f"52 недели (с {fdate(yr['from'])}): максимум {fnum(yr['high'])} п. "
                   f"({fdate(yr['high_date'])}), минимум {fnum(yr['low'])} п. ({fdate(yr['low_date'])})"
                   + (f"; от максимума {pct(dd)}." if dd is not None else "."))
    elif ix["annual_high"] is not None and ix["annual_low"] is not None:
        why = f" (свечи за год не получены: {short_error(yr_err)})" if yr_err else ""
        out.append(f"52 недели по полям ISS ANNUALHIGH/ANNUALLOW{why}: максимум "
                   f"{fnum(ix['annual_high'])} п., минимум {fnum(ix['annual_low'])} п.")
    else:
        out.append("52 недели: " + (f"не получилось — {short_error(yr_err)}." if yr_err
                                     else "в ISS нет данных."))
    out.append(_got(ix["ts"], ix["cached"], now))
    out.append(f"Источник: {SOURCE}. {NOT_ADVICE}")
    return "\n".join(out)


def watchlist(iss: Iss, tickers: list[str], now: float) -> tuple[str, bool]:
    """Сводка по списку из config.json. (текст, всё ли сломалось)."""
    today = msk_today(now)
    if not tickers:
        return "Список tickers в config.json пуст — хозяин добавляет тикеры туда сам.", False
    try:
        quotes = get_quotes(iss, tickers)
    except IssError as e:
        return (f"Сводку собрать не получилось: {e} Список: {', '.join(tickers)}.", True)
    div_missing = False
    lines, notes, failed, partial = [], [], 0, 0
    for t in tickers:
        q = quotes.get(t)
        if q is None:
            failed += 1
            lines.append(f"- {t}: ✗ нет среди акций TQBR по ISS (проверь тикер в config.json)")
            continue
        dec, cur = q["decimals"], q["currency"]
        bits = []
        if q["price"] is None:
            bits.append("цены нет")
        else:
            bits.append(f"{fnum(q['price'], dec)} {cur}")
        if q["change_pct"] is not None:
            bits.append(f"день {pct(q['change_pct'])}")
        else:
            bits.append("день: сделок ещё не было")
        try:
            yr = year_range(iss, t, today, q["high"], q["low"], day=q["trade_date"])
            dd = drawdown(q["price"], yr.get("high"))
            bits.append(f"от макс. 52н {pct(dd)}" if dd is not None else "52н: нет данных")
        except IssError as e:
            partial += 1
            bits.append(f"52н: ✗ {short_error(e)}")
        try:
            history, source = dividend_history(iss, t)
            y = div_yield(history, q["price"], today)
            if source != SOURCE and not y["count"]:
                dy = "див. 12 мес: нет записей в истории эмитента"
            else:
                dy = f"див. 12 мес {fnum(y['pct'], 2)} %" if y["pct"] is not None else "див.: нет цены"
            if y["last"]:
                dy += f" (посл. реестр {fdate(y['last']['date'])})"
            elif source == SOURCE:
                dy += " (выплат в ISS нет)"
            if source != SOURCE:
                dy += f", источник — {source}"
            bits.append(dy)
        except IssError as e:
            div_missing = True
            partial += 1
            bits.append(f"див.: ✗ {short_error(e)}")
        lines.append(f"- {t} ({q['name']}): " + "; ".join(bits))
    head = [f"Список наблюдения, {SOURCE}, площадка TQBR, бумаг: {len(tickers)}. Цена — последняя "
            "сделка, а если сделок не было — закрытие."]
    any_q = next(iter(quotes.values()), None)
    if any_q:
        head.append(_data_at(any_q["trade_date"], any_q["update_time"], today))
        if any_q["status_raw"] != "T":
            head.append("Сейчас торги не идут (биржа закрыта или перерыв): цифры — последних торгов.")
    if div_missing:
        notes.append("Даты и решения по бумагам с недоступными дивидендами смотри через deep-research.")
    if failed or partial:
        notes.append(f"Помечены ✗: не получено для {failed} бумаг целиком и для {partial} полей.")
    tail = [_got(any_q["ts"], any_q["cached"], now)] if any_q else []
    tail.append(f"Источник по умолчанию: {SOURCE}. Дивидендная доходность — до налога, за 12 мес. по прошедшим "
                f"датам реестра. {NOT_ADVICE}")
    return "\n".join(head + lines + notes + tail), failed == len(tickers)
