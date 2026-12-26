"""Разбор ответов по columns, пустые и неполные ответы, расчёты на известных числах,
пагинация свечей, дивиденды, поиск похожих тикеров."""

import unittest
from datetime import date

import market as mk
from iss import IssError, IssUnexpected, Resp
from testkit import (CANDLE_COLS, IX, NOW, SH, TODAY, Env, block, candle, md_row, paged_candles,
                     quote_doc, sec_row)


def resp(data, method="quote", code=200):
    return Resp(method, code, data, NOW, False)


def c(d, o, cl, h, lo):
    return {"date": date.fromisoformat(d), "end": date.fromisoformat(d), "open": o, "close": cl,
            "high": h, "low": lo, "volume": 1, "value": None}


class Parsing(unittest.TestCase):
    def test_rows_by_column_names_not_position(self):
        a = resp({"b": block(["LAST", "SECID"], [[1.5, "AAA"]])})
        b = resp({"b": block(["SECID", "LAST"], [["AAA", 1.5]])})
        self.assertEqual(mk.rows(a, "b"), mk.rows(b, "b"))
        self.assertEqual(mk.rows(a, "b")[0]["LAST"], 1.5)

    def test_quote_parsed_by_names_with_shuffled_columns(self):
        doc = quote_doc([sec_row("SBERP", "Сбербанк-п", 300.0)],
                        [md_row("SBERP", 297.0, high=302.0, low=296.0, open_=301.0, vol=1000)])
        # переставим колонки marketdata задом наперёд вместе с данными
        md = doc["marketdata"]
        md["columns"] = md["columns"][::-1]
        md["data"] = [row[::-1] for row in md["data"]]
        q = mk.parse_quote(resp(doc), "SBERP")
        self.assertEqual((q["last"], q["prev"], q["high"], q["low"], q["open"], q["volume"]),
                         (297.0, 300.0, 302.0, 296.0, 301.0, 1000.0))
        self.assertEqual(q["price_kind"], "последняя сделка")
        self.assertAlmostEqual(q["change_abs"], -3.0)
        self.assertAlmostEqual(q["change_pct"], -1.0)
        self.assertEqual(q["trade_date"], TODAY)
        self.assertEqual(q["currency"], "₽")
        self.assertEqual(q["update_time"], "11:45:00")

    def test_missing_block_or_column_is_unexpected(self):
        with self.assertRaises(IssUnexpected) as e:
            mk.rows(resp({"description": block(["name"], [])}, "dividends"), "dividends",
                    ("registryclosedate", "value"))
        self.assertIn("нет блока dividends", str(e.exception))
        self.assertIn("description", str(e.exception))
        self.assertIn("метод dividends", str(e.exception))
        with self.assertRaises(IssUnexpected) as e:
            mk.rows(resp({"candles": block(["open", "close"], [])}, "candles"), "candles",
                    ("open", "close", "high"))
        self.assertIn("high", str(e.exception))

    def test_row_length_mismatch_is_unexpected(self):
        with self.assertRaises(IssUnexpected):
            mk.rows(resp({"b": block(["A", "B"], [[1]])}), "b")

    def test_no_last_outside_session(self):
        doc = quote_doc([sec_row("X5", "КЦ ИКС 5", 2371, dec=1)],
                        [md_row("X5", None, status="N")])
        q = mk.parse_quote(resp(doc), "X5")
        self.assertIsNone(q["last"])
        self.assertEqual(q["price"], 2371)
        self.assertEqual(q["price_kind"], "закрытие прошлой сессии")
        self.assertIsNone(q["change_abs"])
        text = mk.text_quote(q, None, None, NOW)
        self.assertIn("Биржа сейчас закрыта", text)
        self.assertIn("сегодня ещё не было сделок", text)
        self.assertIn("2 371,0 ₽", text)
        self.assertIn("17.11.2026", text)

    def test_old_trade_date_and_zero_values(self):
        # утро до торгов: данные вчерашней сессии, LOW=0 и LAST=0 у ISS значат «нет данных»
        doc = quote_doc([sec_row("SBERP", "Сбербанк-п", 300.0)],
                        [md_row("SBERP", 0, high=305.0, low=0, open_=299.0, status="N")],
                        trade_date="2026-11-17")
        q = mk.parse_quote(resp(doc), "SBERP")
        self.assertIsNone(q["last"])
        self.assertIsNone(q["low"])
        self.assertEqual(q["price"], 300.0)
        self.assertEqual(q["trade_date"], date(2026, 11, 17))
        text = mk.text_quote(q, None, None, NOW)
        self.assertIn("Сессия 17.11.2026: открытие 299,00 ₽, максимум 305,00 ₽.", text)
        self.assertIn("Данные на: 17.11.2026 11:45:00 МСК — сегодня торгов ещё не было", text)

    def test_lclose_preferred_over_prev_when_no_last(self):
        doc = quote_doc([sec_row("X5", "x", 2371)], [md_row("X5", None, status="N", lclose=2400)])
        q = mk.parse_quote(resp(doc), "X5")
        self.assertEqual(q["price"], 2400)
        self.assertEqual(q["price_kind"], "официальная цена закрытия дня")

    def test_empty_marketdata_rows(self):
        doc = quote_doc([sec_row("X5", "x", 2371)], [])
        q = mk.parse_quote(resp(doc), "X5")
        self.assertEqual(q["price"], 2371)
        self.assertIsNone(q["status_raw"])
        self.assertIsNone(q["volume"])

    def test_no_price_at_all(self):
        s = sec_row("X5", "x", None)
        s["PREVLEGALCLOSEPRICE"] = None
        q = mk.parse_quote(resp(quote_doc([s], [])), "X5")
        self.assertIsNone(q["price"])
        self.assertIn("ISS не дал ни одной цены", mk.text_quote(q, None, None, NOW))

    def test_unknown_secid_is_none(self):
        self.assertIsNone(mk.parse_quote(resp(quote_doc([], [])), "SBERR"))

    def test_num_and_dates(self):
        self.assertEqual(mk.num(5), 5.0)
        self.assertEqual(mk.num("1,5"), 1.5)
        self.assertIsNone(mk.num(None))
        self.assertIsNone(mk.num(True))
        self.assertIsNone(mk.num("abc"))
        self.assertIsNone(mk.num(float("nan")))
        self.assertEqual(mk.pdate("2026-07-18 00:00:00"), date(2026, 7, 18))
        self.assertIsNone(mk.pdate("18.07.2026"))
        self.assertIsNone(mk.pdate("2026-02-30"))


class Calculations(unittest.TestCase):
    def test_change(self):
        a, p = mk.change(297.0, 300.0)
        self.assertAlmostEqual(a, -3.0)
        self.assertAlmostEqual(p, -1.0)
        self.assertEqual(mk.change(None, 300), (None, None))
        self.assertEqual(mk.change(1, 0), (None, None))

    def test_drawdown(self):
        self.assertAlmostEqual(mk.drawdown(297.0, 330.0), -10.0)
        self.assertAlmostEqual(mk.drawdown(330.0, 330.0), 0.0)
        self.assertIsNone(mk.drawdown(None, 330.0))

    def test_max_drawdown(self):
        cs = [c("2026-01-01", 100, 100, 101, 99), c("2026-01-02", 100, 120, 121, 99),
              c("2026-01-03", 120, 90, 121, 89), c("2026-01-04", 90, 130, 131, 89),
              c("2026-01-05", 130, 117, 131, 116)]
        dd, peak, trough = mk.max_drawdown(cs)
        self.assertAlmostEqual(dd, -25.0)
        self.assertEqual((peak, trough), (date(2026, 1, 2), date(2026, 1, 3)))
        self.assertEqual(mk.max_drawdown(cs[:2]), (0.0, None, None))

    def test_summarize(self):
        cs = [c("2026-01-01", 100, 110, 112, 95), c("2026-01-02", 110, 99, 111, 98),
              c("2026-01-03", 99, 121, 125, 97)]
        s = mk.summarize(cs)
        self.assertEqual((s["low"], s["low_date"]), (95, date(2026, 1, 1)))
        self.assertEqual((s["high"], s["high_date"]), (125, date(2026, 1, 3)))
        self.assertAlmostEqual(s["change_abs"], 21.0)
        self.assertAlmostEqual(s["change_pct"], 21.0)
        self.assertAlmostEqual(s["mdd"], -10.0)
        self.assertIsNone(mk.summarize([]))

    def test_div_yield_window_and_future(self):
        divs = [{"date": date(2025, 11, 18), "value": 10.0, "rub": True, "currency": "₽"},  # ровно год назад — нет
                {"date": date(2025, 11, 19), "value": 20.0, "rub": True, "currency": "₽"},
                {"date": date(2026, 7, 18), "value": 30.0, "rub": True, "currency": "₽"},
                {"date": date(2026, 8, 1), "value": 1.0, "rub": False, "currency": "USD"},
                {"date": date(2026, 12, 20), "value": 40.0, "rub": True, "currency": "₽"}]
        y = mk.div_yield(divs, 250.0, TODAY)
        self.assertAlmostEqual(y["sum"], 50.0)
        self.assertAlmostEqual(y["pct"], 20.0)
        self.assertEqual(y["count"], 2)
        self.assertEqual(y["skipped"], 1)
        self.assertEqual(y["last"]["date"], date(2026, 8, 1))
        self.assertEqual([d["date"] for d in y["future"]], [date(2026, 12, 20)])
        self.assertIsNone(mk.div_yield(divs, None, TODAY)["pct"])
        self.assertEqual(mk.div_yield([], 100.0, TODAY)["pct"], 0.0)

    def test_year_ago_leap(self):
        self.assertEqual(mk.year_ago(date(2028, 2, 29)), date(2027, 2, 28))

    def test_formats(self):
        self.assertEqual(mk.fnum(1234567.891, 2), "1 234 567,89")
        self.assertEqual(mk.fnum(-0.001, 2), "0,00")
        self.assertEqual(mk.signed(3, 2), "+3,00")
        self.assertEqual(mk.signed(-3, 1), "-3,0")
        self.assertEqual(mk.signed(0, 2), "0,00")
        self.assertEqual(mk.pct(-10), "-10,00 %")
        self.assertEqual(mk.fval(34.84), "34,84")
        self.assertEqual(mk.fval(0.5328), "0,5328")
        self.assertEqual(mk.fval(30.0), "30,00")


class Network(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.iss = self.env.iss()

    def tearDown(self):
        self.env.cleanup()

    def test_candles_pagination(self):
        rows = [candle(f"2026-11-{d:02d}", 100 + d, 101 + d, 102 + d, 99 + d) for d in range(1, 8)]
        path = f"{SH}/SBERP/candles.json"
        self.env.fake.data[path] = paged_candles({"*": rows}, page=3)
        cs = mk.get_candles(self.iss, "SBERP", date(2026, 11, 1), TODAY, 24, TODAY)
        self.assertEqual([x["date"].day for x in cs], [1, 2, 3, 4, 5, 6, 7])
        starts = [q.get("start") for p, q, _ in self.env.fake.hits if p == path]
        self.assertEqual(starts, ["0", "3", "6", "7"])
        q = self.env.fake.hits[0][1]
        self.assertEqual((q["interval"], q["from"], q["till"]), ("24", "2026-11-01", "2026-11-18"))

    def test_candles_page_not_moving_is_unexpected(self):
        rows = [candle("2026-11-01", 1, 2, 3, 0), candle("2026-11-02", 1, 2, 3, 0)]
        self.env.fake.data[f"{SH}/SBERP/candles.json"] = {"candles": block(CANDLE_COLS, rows)}
        with self.assertRaises(IssUnexpected) as e:
            mk.get_candles(self.iss, "SBERP", date(2026, 11, 1), TODAY, 24, TODAY)
        self.assertIn("не сдвигается", str(e.exception))

    def test_candles_empty(self):
        self.env.fake.data[f"{SH}/SBERP/candles.json"] = {"candles": block(CANDLE_COLS, [])}
        self.assertEqual(mk.get_candles(self.iss, "SBERP", date(2026, 11, 1), TODAY, 24, TODAY), [])

    def test_year_range_with_today(self):
        yr = mk.year_range(self.iss, "SBERP", TODAY, 302.0, 296.0)
        self.assertEqual((yr["high"], yr["high_date"]), (330, date(2026, 3, 10)))
        self.assertEqual((yr["low"], yr["low_date"]), (250, date(2026, 6, 1)))
        self.assertEqual(yr["from"], date(2025, 11, 19))
        q = self.env.fake.hits[0][1]
        self.assertEqual((q["from"], q["till"]), ("2025-11-19", "2026-11-17"))

    def test_year_range_today_is_new_high(self):
        yr = mk.year_range(self.iss, "SBERP", TODAY, 400.0, 296.0)
        self.assertEqual((yr["high"], yr["high_date"]), (400.0, TODAY))
        yr = mk.year_range(self.iss, "SBERP", TODAY, 400.0, 100.0, day=date(2026, 11, 17))
        self.assertEqual(yr["high_date"], date(2026, 11, 17))
        self.assertEqual((yr["low"], yr["low_date"]), (100.0, date(2026, 11, 17)))

    def test_dividends(self):
        divs = mk.get_dividends(self.iss, "SBERP")
        self.assertEqual([d["value"] for d in divs], [20.0, 25.0, 30.0])
        self.assertTrue(all(d["rub"] for d in divs))

    def test_dividends_method_changed(self):
        # так 18.11.2026 отвечал настоящий ISS: описание бумаги вместо выплат
        self.env.fake.data["/securities/SBERP/dividends.json"] = {
            "description": block(["name", "title", "value"], [["SECID", "Код", "SBERP"]]),
            "boards": block(["secid", "boardid"], [["SBERP", "TQBR"]])}
        with self.assertRaises(IssUnexpected) as e:
            mk.get_dividends(self.iss, "SBERP")
        self.assertIn("ISS ответил неожиданно", str(e.exception))
        self.assertIn("метод dividends", str(e.exception))

    def test_index(self):
        ix = mk.get_index(self.iss)
        self.assertEqual(ix["value"], 2475.0)
        self.assertAlmostEqual(ix["change_abs"], -25.0)
        self.assertAlmostEqual(ix["change_pct"], -1.0)
        self.assertEqual(ix["trade_date"], TODAY)
        self.assertEqual(self.env.fake.hits[0][0], f"{IX}/IMOEX.json")

    def test_typo_suggestions(self):
        sug = mk.suggest(self.iss, "SBERR")
        ids = [s for s, _ in sug]
        self.assertEqual(set(ids[:2]), {"SBERP", "SBER"})
        self.assertNotIn("FIXSBER", ids)                 # не TQBR
        qs = [q["q"] for p, q, _ in self.env.fake.hits if p == "/securities.json"]
        self.assertEqual(qs, ["SBERR", "SBE"])

    def test_suggest_by_name(self):
        self.assertEqual([s for s, _ in mk.suggest(self.iss, "Лукойл")], ["LKOH"])

    def test_get_quote_unknown(self):
        with self.assertRaises(IssError) as e:
            mk.get_quote(self.iss, "sberr")
        self.assertEqual(e.exception.kind, "unknown_secid")
        self.assertIn("SBERR", str(e.exception))
        self.assertIn("SBERP (Сбербанк-п)", str(e.exception))

    def test_private_input_not_sent(self):
        for bad in ("0" * 20, "demo@example.invalid", "x" * 50, "", None, 5,
                    "SBERP 1000 шт", "Сбер на 50000", "SBERP;LKOH", "../../etc"):
            with self.assertRaises(IssError):
                mk.get_quote(self.iss, bad)
        self.assertEqual(self.env.fake.count(), 0)

    def test_batch_quotes(self):
        qs = mk.get_quotes(self.iss, ["SBERP", "ZZZZ", "X5"])
        self.assertEqual(sorted(qs), ["SBERP", "X5"])
        self.assertEqual(self.env.fake.count(), 1)
        self.assertEqual(self.env.fake.hits[0][1]["securities"], "SBERP,ZZZZ,X5")


if __name__ == "__main__":
    unittest.main()
