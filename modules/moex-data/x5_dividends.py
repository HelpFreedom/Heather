"""Опубликованная дивидендная история ПАО «Корпоративный центр ИКС 5»."""

from datetime import date
from html.parser import HTMLParser
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from iss import Cache, TTL_REF, USER_AGENT

URL = "https://www.x5.ru/ru/investors/dividends/"
SOURCE = f"дивидендная история X5 ({URL})"
MAX_BYTES = 512_000
HEADERS = ("дата закрытия реестра", "дивиденды на одну акцию, руб.")
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря")


class _FixedPage(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        return None


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.depth = 0
        self.table = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
        if self.depth != 1:
            return
        if tag == "tr":
            self.row = []
            self.cell = None
        elif tag in ("th", "td") and self.row is not None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):
        if self.depth == 1 and self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if self.depth == 1:
            if tag in ("th", "td") and self.cell is not None:
                self.row.append(" ".join("".join(self.cell).replace("\u200b", "").split()))
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.table.append(self.row)
                self.row = self.cell = None
            elif tag == "table":
                self.tables.append(self.table)
                self.table = []
                self.row = self.cell = None
        if tag == "table" and self.depth:
            self.depth -= 1


def parse_history(html: str) -> list[list]:
    parser = _Tables()
    parser.feed(html)
    parser.close()
    candidates = [t for t in parser.tables if t and set(HEADERS) <= {v.casefold() for v in t[0]}]
    if len(candidates) != 1:
        raise ValueError("не найдена однозначная таблица дивидендной истории X5")
    headings, *rows = candidates[0]
    headings = [v.casefold() for v in headings]
    if any(headings.count(name) != 1 for name in HEADERS):
        raise ValueError("повторяющиеся столбцы дивидендной истории X5")
    date_col, value_col = (headings.index(name) for name in HEADERS)
    history = []
    for row in rows:
        if len(row) != len(headings):
            raise ValueError("неполная строка дивидендной истории X5")
        when = re.fullmatch(r"(\d{1,2}) (\S+) (\d{4})(?: г\.)?", row[date_col].casefold())
        amount = row[value_col].replace(" ", "")
        if when is None or not re.fullmatch(r"[0-9]+(?:,[0-9]+)?", amount):
            raise ValueError("неизвестный формат даты или суммы в истории X5")
        day, month, year = when.groups()
        when_iso = date(int(year), MONTHS.index(month) + 1, int(day)).isoformat()
        history.append([when_iso, float(amount.replace(",", "."))])
    return history


def _records(history) -> list[dict]:
    if not isinstance(history, list) or not history:
        raise ValueError("пустая таблица дивидендной истории X5")
    dates_and_values = set()
    records = []
    for row in history:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("неверная запись дивидендной истории X5")
        when, amount = row
        if (not isinstance(when, str) or type(amount) not in (int, float)
                or not 0 < amount < float("inf")):
            raise ValueError("неверная дата или сумма в истории X5")
        day = date.fromisoformat(when)
        if (day, amount) in dates_and_values:
            raise ValueError("повторяющаяся запись в истории X5")
        dates_and_values.add((day, amount))
        records.append({"date": day, "value": amount, "currency": "₽", "rub": True})
    return sorted(records, key=lambda row: row["date"])


def get_history(cache: Cache, timeout: float) -> list[dict]:
    cached = cache.get(URL, TTL_REF)
    if cached is not None:
        try:
            return _records(cached[0])
        except ValueError:
            pass
    req = Request(URL, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    opener = build_opener(ProxyHandler({}), _FixedPage())
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.headers.get_content_type() != "text/html":
                raise ValueError("сайт X5 вернул не HTML")
            body = resp.read(MAX_BYTES + 1)
    except HTTPError as e:
        e.close()
        raise OSError(f"сайт X5 вернул HTTP {e.code}") from e
    if len(body) > MAX_BYTES:
        raise ValueError("ответ сайта X5 слишком большой")
    history = parse_history(body.decode("utf-8"))
    records = _records(history)
    cache.put(URL, history)
    return records
