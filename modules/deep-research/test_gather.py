"""Проверки работы с поисковыми источниками без сетевых запросов."""

import hashlib
import ssl
import threading
import time
import unittest
import unittest.mock

import gather
import moex_tls
from testkit import LocalServer, RawServer, _Handler

CFG = {"proxy_https": "", "searxng_url": ""}


class Text(unittest.TestCase):
    def test_html_to_text_drops_scripts_menus_and_keeps_paragraphs(self):
        title, text = gather.html_to_text(
            "<html><head><title> Новость дня </title><script>alert('x')</script></head><body>"
            "<nav>Меню</nav><h1>Заголовок</h1><p>Первый&nbsp;абзац текста.</p>"
            "<div>Второй <b>абзац</b>.</div><footer>Подвал</footer></body></html>")
        self.assertEqual(title, "Новость дня")
        self.assertEqual(text, "Заголовок\nПервый абзац текста.\nВторой абзац.")

    def test_broken_html_does_not_crash(self):
        self.assertIn("текст", gather.html_to_text("<p>текст <b>без конца <div")[1])

    def test_decode_by_header_meta_and_guess(self):
        self.assertEqual(gather.decode("привет".encode("cp1251"), "text/html; charset=windows-1251"),
                         "привет")
        raw = b'<meta charset="windows-1251">' + "привет".encode("cp1251")
        self.assertIn("привет", gather.decode(raw, "text/html"))
        self.assertEqual(gather.decode("привет".encode("cp1251"), ""), "привет")   # не UTF-8 — 1251
        self.assertEqual(gather.decode("привет".encode(), "text/html; charset=нет-такой"), "привет")

    def test_excerpt_keeps_paragraphs_about_the_query(self):
        lines = [f"Посторонний абзац номер {i} про погоду и спорт." for i in range(400)]
        lines[200] = "Совет директоров рекомендовал дивиденды 12,5 рубля."
        lines[201] = "Сосед снизу: дата реестра 9 декабря."
        out = gather.excerpt("\n".join(lines), gather.stems("дивиденды совет директоров"), 600)
        self.assertLessEqual(len(out), 700)
        self.assertIn("рекомендовал дивиденды 12,5", out)
        self.assertIn("дата реестра 9 декабря", out)              # сосед идёт вместе
        short = "короткая страница"
        self.assertEqual(gather.excerpt(short, ["x"], 600), short)
        self.assertIn("обрезана", gather.excerpt("\n".join(lines), ["нетслова"], 600))

    def test_stems(self):
        self.assertEqual(gather.stems("Татнефть дивиденды за 2026 год"), ["татнеф", "дивиден"])


class Addresses(unittest.TestCase):
    def test_readable(self):
        for u in ("https://www.tatneft.ru/dividends", "http://e-disclosure.ru/portal/x.aspx?id=1"):
            self.assertTrue(gather.readable(u), u)
        for u in ("ftp://a.ru/x", "https://a.ru/report.pdf", "https://www.youtube.com/watch?v=1",
                  "https://t.me/s/channel", "https://www.google.com/search?q=x",
                  "https://yandex.ru/search/?text=x", "http://127.0.0.1/x", "http://router.lan/",
                  "http://localhost:8888/search", "https://searx.example.org/?q=1", "не адрес"):
            self.assertFalse(gather.readable(u), u)
        self.assertTrue(gather.readable("http://127.0.0.1:1/x", allow_private=True))

    def test_moex_trust_is_limited_to_the_exact_https_origin(self):
        url = "https://WWW.MOEX.COM:443/en"
        opener = gather.make_opener(url=url)
        handler = next(h for h in opener.handlers if isinstance(h, moex_tls.MoexHTTPSHandler))
        redirect = next(h for h in opener.handlers if isinstance(h, moex_tls.MoexRedirect))
        req = gather.urllib.request.Request(url)
        same = "https://www.moex.com/ru/"
        self.assertEqual(redirect.redirect_request(req, None, 302, "", {}, same).full_url, same)
        iss = "https://iss.moex.com/iss/"
        self.assertTrue(any(isinstance(h, moex_tls.MoexHTTPSHandler) for h in gather.make_opener(url=iss).handlers))
        response = unittest.mock.Mock()
        self.assertIsNone(redirect.redirect_request(req, response, 302, "", {}, iss))
        response.close.assert_called_once()
        for other in ("https://data.moex.com/iss/", "https://www.moex.com.other.example/",
                      "https://www.moex.com:444/", "http://www.moex.com/", "https://u@www.moex.com/",
                      "https://127.0.0.1/"):
            with self.subTest(other=other):
                ordinary = gather.make_opener(url=other)
                self.assertFalse(any(isinstance(h, moex_tls.MoexHTTPSHandler) for h in ordinary.handlers))
                with self.assertRaises(ssl.SSLCertVerificationError):
                    handler.https_open(gather.urllib.request.Request(other))
                response = unittest.mock.Mock()
                self.assertIsNone(redirect.redirect_request(req, response, 302, "", {}, other))
                response.close.assert_called_once()

    def test_pin_is_checked_before_an_http_request_is_sent(self):
        context = moex_tls._context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(context.cert_store_stats()["x509_ca"], 1)
        for matches in (True, False):
            conn = moex_tls._MoexConnection("www.moex.com", context=context)
            peer = unittest.mock.Mock()
            peer.getpeercert.return_value = b"peer leaf" if matches else b"other leaf from the same CA"

            def tls_connect(connection):
                connection.sock = peer

            pin = hashlib.sha256(b"peer leaf").hexdigest()
            with unittest.mock.patch.object(moex_tls.HTTPSConnection, "connect", tls_connect), \
                    unittest.mock.patch.object(moex_tls, "LEAF_SHA256", pin):
                if matches:
                    conn.request("GET", "/")
                    peer.sendall.assert_called_once()
                else:
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        conn.request("GET", "/")
                    peer.sendall.assert_not_called()
                    peer.close.assert_called_once()
            conn.close()

    def test_public_redirect_blocks_local_and_non_http_targets(self):
        opener = gather.make_opener(url="https://example.com/")
        handler = next(h for h in opener.handlers if isinstance(h, gather._PublicRedirect))
        req = gather.urllib.request.Request("https://example.com/")
        for target in ("http://127.0.0.1/", "https://[::1]/", "http://host.internal/", "ftp://example.com/"):
            response = unittest.mock.Mock()
            self.assertIsNone(handler.redirect_request(req, response, 302, "", {}, target))
            response.close.assert_called_once()

    def test_rank_puts_planned_and_primary_first(self):
        res = [{"url": "https://blog.example.com/a", "rank": 0, "hits": 1},
               {"url": "https://www.interfax.ru/business/1", "rank": 4, "hits": 1},
               {"url": "https://www.e-disclosure.ru/portal/event.aspx?EventId=1", "rank": 6, "hits": 1},
               {"url": "https://www.tatneft.ru/dividends", "rank": 9, "hits": 1},
               {"url": "https://smart-lab.ru/x", "rank": 5, "hits": 3}]
        order = [gather.host_of(r["url"]) for r in gather.rank(res, ["tatneft.ru"])]
        self.assertEqual(order[:2], ["www.tatneft.ru", "www.e-disclosure.ru"])
        self.assertLess(order.index("smart-lab.ru"), order.index("www.interfax.ru"))  # три попадания

    def test_browser_bonus_breaks_a_tie_but_keeps_stronger_official_result(self):
        first = {"url": "https://cbr.ru/topic", "rank": 0}
        tied = {"url": "https://example.org/topic", "rank": 0}
        eligible = {"url": "https://docs.python.org/topic", "rank": 0}
        rows = [tied, eligible, first]
        self.assertEqual(gather.rank(rows), [first, tied, eligible])
        self.assertEqual(gather.rank(rows, browser_urls={eligible["url"]}), [first, eligible, tied])

    def test_fetch_classifies_dynamic_and_empty_but_skips_access_challenges(self):
        url = "https://example.org/article"
        for html, reason in (("<body><script>render()</script></body>", "dynamic"),
                             ("<body></body>", "empty_text"),
                             ("<body>Verify you are human. <script>render()</script></body>", None),
                             ("<body><script src='/cdn-cgi/challenge-platform/test'></script></body>", None)):
            with self.subTest(reason=reason), unittest.mock.patch.object(
                    gather, "_get", return_value=(html.encode(), "text/html", url)):
                page = gather.fetch_page(url, CFG, 10)
                self.assertFalse(page["ok"])
                self.assertEqual(page.get("browser_reason"), reason)

    def test_fetch_marks_network_failures_for_browser_fallback(self):
        url = "https://example.org/article"
        with unittest.mock.patch.object(gather, "_get", side_effect=TimeoutError):
            page = gather.fetch_page(url, CFG, 10)
        self.assertFalse(page["ok"])
        self.assertEqual(page["browser_reason"], "network")

    def test_reads_public_iss_table_and_ignores_json_on_other_domains(self):
        table = b'{"dividends":{"columns":["secid","value"],"data":[["TATNP",7.5]]}}'
        for host in ("iss.moex.com", "www.moex.com", "example.org"):
            url = f"https://{host}/iss/securities/TATNP/dividends.json"
            with self.subTest(host=host), unittest.mock.patch.object(gather, "_get", return_value=(table, "application/json", url)):
                page = gather.fetch_page(url, CFG, 10)
            self.assertEqual(page["ok"], host == "iss.moex.com")
            if page["ok"]:
                self.assertEqual(page["text"], 'dividends | secid="TATNP" | value=7.5')

    def test_pick_pages_limits_per_site_and_skips_seen(self):
        res = [{"url": f"https://a.ru/{i}"} for i in range(5)] + \
              [{"url": "https://b.ru/doc.pdf"}, {"url": "https://b.ru/1"}, {"url": "https://c.ru/1"}]
        seen = {gather.norm_url("https://c.ru/1")}
        self.assertEqual(gather.pick_pages(res, 5, seen=seen),
                         ["https://a.ru/0", "https://a.ru/1", "https://b.ru/1"])
        self.assertEqual(gather.pick_pages(res, 5, seen=seen), ["https://a.ru/2", "https://a.ru/3"])

    def test_video_bonus_moves_a_tie_but_preserves_primary_sources(self):
        web = {"url": "https://blog.example.org/article", "rank": 0}
        primary = {"url": "https://www.sec.gov/report", "rank": 3}
        clip = {"url": "https://www.youtube.com/watch?v=aBcDeFgH123", "rank": 0,
                "via": "youtube-study", "priority_bonus_pct": 0}
        self.assertEqual(gather.rank([web, clip, primary]), [primary, web, clip])
        clip["priority_bonus_pct"] = 5
        self.assertEqual(gather.rank([web, clip, primary]), [primary, clip, web])


class Network(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = LocalServer()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def cfg(self, **kw):
        return {**CFG, "searxng_url": self.srv.base, **kw}

    def test_searxng_results_merged_across_queries(self):
        b = self.srv.base
        _Handler.search = {"results": [{"url": f"{b}/page", "title": "А  Б", "content": "текст " * 100},
                                       {"url": f"{b}/page2", "title": "В"}, {"title": "без адреса"}],
                           "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]}
        res, notes = gather.search_all(["один", "два"], self.cfg(), time.monotonic() + 10)
        self.assertEqual(sorted(r["url"] for r in res), [f"{b}/page", f"{b}/page2"])
        self.assertEqual({r["hits"] for r in res}, {2})            # нашлась в обоих запросах
        self.assertEqual(res[0]["title"], "А Б")
        self.assertLessEqual(len(res[0]["snippet"]), gather.SNIPPET_MAX)
        self.assertEqual(notes, ["SearXNG: не ответили движки duckduckgo (CAPTCHA)"])

    def test_searxng_down_or_empty_is_a_note_not_a_crash(self):
        res, notes = gather.search_all(["x"], {**CFG, "searxng_url": "http://127.0.0.1:9"},
                                       time.monotonic() + 5)
        self.assertEqual(res, [])
        self.assertTrue(notes and notes[0].startswith("SearXNG:"))
        _Handler.search = {"results": [], "unresponsive_engines": [["google", "timeout"]]}
        res, notes = gather.search_all(["x"], self.cfg(), time.monotonic() + 5)
        self.assertEqual(res, [])
        self.assertIn("не ответили движки google", notes[0])

    def test_silent_searxng_does_not_hang(self):
        raw = RawServer()                                            # принимает и молчит
        try:
            t0 = time.monotonic()
            with unittest.mock.patch.object(gather, "SEARCH_TIMEOUT", 1.0):
                res, notes = gather.search_searxng("x", f"http://127.0.0.1:{raw.port}", 1.0)
            self.assertLess(time.monotonic() - t0, 4)
            self.assertEqual(res, [])
            self.assertTrue(notes)
        finally:
            raw.close()

    def test_search_deadline_keeps_completed_queries_without_waiting_for_the_rest(self):
        release = threading.Event()

        def search(query, base, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 0.3)
            if query == "медленный":
                release.wait(3)
            return [{"url": f"https://example.com/{query}"}], ""

        try:
            with unittest.mock.patch.object(gather, "search_searxng", search):
                started = time.monotonic()
                res, notes = gather.search_all(["медленный", "быстрый"], CFG, started + 0.3)
                self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual([r["url"] for r in res], ["https://example.com/быстрый"])
            self.assertIn("часть запросов", " ".join(notes))
        finally:
            release.set()

    def test_page_is_read_and_cleaned(self):
        p = gather.fetch_page(f"{self.srv.base}/page", CFG, 5, allow_private=True)
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["title"], "Совет директоров рекомендовал дивиденды")
        self.assertIn("12,5 рубля на акцию", p["text"])
        for junk in ("СКРИПТ-НЕ-ТЕКСТ", "Меню сайта", "Подвал сайта"):
            self.assertNotIn(junk, p["text"])
        self.assertIn("кодировка", gather.fetch_page(f"{self.srv.base}/cp1251", CFG, 5, True)["text"])

    def test_pages_that_cannot_be_read_say_why(self):
        b = self.srv.base
        for path, why in (("/gone404", "отказ 404"), ("/forbidden", "отказ 403"),
                          ("/tiny", "текста почти нет"), ("/file", "не страница")):
            p = gather.fetch_page(b + path, CFG, 5, allow_private=True)
            self.assertFalse(p["ok"], path)
            self.assertIn(why, p["error"], path)
        self.assertEqual(gather.fetch_page("http://127.0.0.1:1/x", CFG, 5)["error"],
                         "не читаю такие адреса")                   # внутренний адрес без разрешения

    def test_slow_and_dead_sites_do_not_hold_the_others(self):
        raw = RawServer()                                            # «сайт компании молчит»
        try:
            b = self.srv.base
            urls = [f"http://127.0.0.1:{raw.port}/dividends", f"{b}/slow", f"{b}/page", f"{b}/page2"]
            t0 = time.monotonic()
            pages = gather.fetch_pages(urls, CFG, time.monotonic() + 2.5, per_page=2.0,
                                       allow_private=True)
            took = time.monotonic() - t0
            self.assertLess(took, 3.5)                              # не 4 секунды /slow и не вечность
            self.assertEqual([p["ok"] for p in pages], [False, False, True, True])
            self.assertEqual([p["url"] for p in pages], urls)       # порядок как просили
            for p in pages[:2]:
                self.assertRegex(p["error"], "не ответила|не успела")
        finally:
            raw.close()

    def test_no_urls_no_work(self):
        self.assertEqual(gather.fetch_pages([], CFG, time.monotonic() + 1), [])


if __name__ == "__main__":
    unittest.main()
