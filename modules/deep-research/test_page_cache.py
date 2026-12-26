import json
import tempfile
import unittest
from email.message import Message
from email.utils import formatdate
from pathlib import Path

from page_cache import MAX_AGE, MARKET_AGE, PageCache, age_limit, cache_policy, url_key


ARTICLE = "https://example.org/disclosure"
TEXT = "Публичный отчёт содержит проверяемое описание события. " * 12


class CachePolicyTests(unittest.TestCase):
    def test_restrictive_freshness_and_provenance(self):
        headers = Message()
        headers["Cache-Control"] = 'public, max-age="7200"'
        headers["Cache-Control"] = "s-maxage=900, must-revalidate"
        headers["Date"] = formatdate(1000, usegmt=True)
        headers["Age"] = "40"
        headers["Vary"] = "Accept-Encoding"
        self.assertEqual(cache_policy(headers, now=1100), {"fresh_for": 800, "requires_revalidation": False})
        self.assertIsNone(cache_policy(headers, now=1900))
        self.assertIsNone(cache_policy(headers, authenticated=True, now=1100))

    def test_ambiguous_personalized_or_uncacheable_headers_are_not_admitted(self):
        base = {"cache-control": "public, max-age=3600"}
        cases = [
            {}, {"Cache-Control": "public"}, {"Cache-Control": "public, max-age=-1"},
            {"Cache-Control": "max-age=3600, max-age=500"}, {"Cache-Control": "max-age=bad, s-maxage=300"},
            {"Cache-Control": 'extension="max-age=900, public"'},
            *({"Cache-Control": f"public, max-age=3600, {directive}"}
              for directive in ("no-store", "private", 'private="set-cookie"', "no-cache")),
            *({**base, header: value} for header, value in (
                ("Set-Cookie", "visitor=opaque"), ("Set-Cookie2", ""), ("Vary", "Accept-Language"), ("Vary", "*"),
                ("Age", "new"), ("Date", "broken"))),
        ]
        for headers in cases:
            with self.subTest(headers=headers):
                self.assertIsNone(cache_policy(headers, now=1000))

    def test_explicit_public_expires_and_day_cap(self):
        headers = {"Cache-Control": "public", "Expires": formatdate(2000, usegmt=True)}
        self.assertEqual(cache_policy(headers, now=1100)["fresh_for"], 900)
        self.assertEqual(cache_policy({"Cache-Control": "max-age=999999"}, now=1000)["fresh_for"], MAX_AGE)

    def test_current_and_market_questions_use_separate_freshness(self):
        self.assertEqual(age_limit("Как устроена рекурсивная память?"), MAX_AGE)
        self.assertEqual(age_limit("Что известно о дивидендах по акциям?"), MARKET_AGE)
        self.assertEqual(age_limit("Какая котировка была 12 ноября 2024?"), MARKET_AGE)
        self.assertEqual(age_limit("Какова цена на текущий момент?"), 0)
        self.assertEqual(age_limit("Новости эмитента сегодня"), 0)
        self.assertEqual(age_limit("Последние новости Татнефти"), 0)
        self.assertEqual(age_limit("Что было объявлено вчера?"), 0)
        self.assertEqual(age_limit("What changed yesterday?"), 0)
        self.assertEqual(age_limit("Какие решения вышли на этой неделе?"), 0)


class PageCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.now = 2000
        self.cache = PageCache(self.state, clock=lambda: self.now)

    def page(self, url=ARTICLE, *, reader="browser", fresh_for=3600, fetched_at=None, **details):
        return {"ok": True, "url": url, "reader": reader, "text": TEXT, "title": "Отчёт",
                "cache_policy": {"fresh_for": fresh_for, "requires_revalidation": False},
                "fetched_at": fetched_at, **details}

    def test_recreated_instance_reads_bounded_snapshot_without_cookie_or_raw_metadata(self):
        self.assertFalse(self.cache.directory.exists())
        self.assertIsNone(self.cache.get(ARTICLE))
        self.assertFalse(self.cache.directory.exists())
        self.assertTrue(self.cache.put(ARTICLE, self.page(fresh_for=2 * MAX_AGE, response_headers="side data")))
        self.now += 30
        restored = PageCache(self.state, clock=lambda: self.now).get(ARTICLE)
        self.assertEqual(restored, {
            "ok": True, "url": ARTICLE, "requested_url": ARTICLE, "reader": "browser", "title": "Отчёт",
            "text": TEXT, "route": "", "fetched_at": 2000, "expires_at": 2000 + MAX_AGE,
            "cached": True, "error": "",
        })
        self.assertIsNone(self.cache.get(ARTICLE, max_age=0))
        self.assertIsNone(self.cache.get(ARTICLE, max_age=30))
        self.assertEqual(self.cache.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(next(self.cache.directory.glob("*.json")).stat().st_mode & 0o777, 0o600)

    def test_cache_key_preserves_public_code_slug_and_fragment(self):
        self.assertEqual(url_key("https://WWW.MOEX.COM:443/ru/issue.aspx?code=TATNP"),
                         "https://www.moex.com/ru/issue.aspx?code=TATNP")
        tatn = "https://www.moex.com/ru/issue.aspx?code=TATN"
        tatnp = "https://www.moex.com/ru/issue.aspx?code=TATNP"
        self.assertTrue(self.cache.put(tatn, self.page(tatn)))
        self.assertIsNone(self.cache.get(tatnp))
        self.assertTrue(self.cache.put(tatnp, self.page(tatnp, reader="http", text=TEXT + " TATNP")))
        self.assertNotEqual(self.cache.get(tatnp)["text"], self.cache.get(tatn)["text"])
        self.assertIsNone(self.cache.get(tatn + "#section"))
        self.assertIsNone(self.cache.get("https://www.moex.com/ru/issue.aspx/?code=TATN"))

    def test_browser_page_with_redacted_query_has_no_reusable_identity(self):
        self.assertFalse(self.cache.put(ARTICLE + "?period=2025", self.page()))
        self.assertFalse(self.cache.put(ARTICLE + "#/history", self.page()))
        self.assertIsNone(self.cache.get(ARTICLE + "?period=2025"))

    def test_sensitive_requested_or_final_url_never_writes(self):
        excluded = (
            "http://example.org/report", "https://127.0.0.1/report", "https://internal.local/report",
            "https://person@example.org/report", "https://example.org/report?Access%5FToken=ABC",
            "https://example.org/report?search=someone%40example.org", "https://example.org/account/report",
            "https://example.org/report?code=auth-code", "https://www.moex.com/ru/issue.aspx?code=TATN&code=TATNP",
            "https://www.moex.com/ru/issue.aspx?code=long-authorization-code",
        )
        for url in excluded:
            with self.subTest(url=url):
                self.assertIsNone(url_key(url))
                self.assertFalse(self.cache.put(url, self.page()))
                self.assertFalse(self.cache.put(ARTICLE, self.page(url)))
        self.assertFalse(self.cache.directory.exists())

    def test_failed_data_dynamic_shells_and_revalidation_only_never_write(self):
        for props in ({"ok": False}, {"cached": True}, {"cache_policy": None}, {"text": "Loading"},
                      {"browser_reason": "dynamic"}, {"cache_policy": {"fresh_for": 1, "requires_revalidation": True}}):
            self.assertFalse(self.cache.put(ARTICLE, self.page(**props)))
        self.assertFalse(self.cache.directory.exists())

    def test_cleanup_and_entry_bound(self):
        cache = PageCache(self.state, clock=lambda: self.now, max_entries=2)
        self.assertTrue(cache.put(ARTICLE + "/old", self.page(ARTICLE + "/old", fresh_for=8)))
        self.assertTrue(cache.put(ARTICLE + "/middle", self.page(ARTICLE + "/middle", fresh_for=40)))
        self.assertTrue(cache.put(ARTICLE + "/latest", self.page(ARTICLE + "/latest", fresh_for=30)))
        self.assertIsNone(cache.get(ARTICLE + "/old"))
        self.assertEqual(len(list(cache.directory.glob("*.json"))), 2)
        self.now += 35
        cache.prune()
        self.assertIsNone(cache.get(ARTICLE + "/latest"))
        self.assertEqual(len(list(cache.directory.glob("*.json"))), 1)

    def test_byte_bound_and_lock_contention_fall_back_safely(self):
        cache = PageCache(self.state, clock=lambda: self.now, max_bytes=1600)
        first, second = ARTICLE + "/one", ARTICLE + "/two"
        self.assertTrue(cache.put(first, self.page(first)))
        with cache._lock():
            self.assertFalse(cache.put(second, self.page(second)))
            self.assertIsNotNone(cache.get(first))
        self.assertTrue(cache.put(second, self.page(second)))
        self.assertIsNone(cache.get(first))
        self.assertIsNotNone(cache.get(second))
        self.assertFalse(cache.put(first, self.page(first, text=TEXT * 100)))

    def test_older_observation_cannot_overwrite_or_invalidate_newer_snapshot(self):
        self.assertTrue(self.cache.put(ARTICLE, self.page(fetched_at=self.now - 10)))
        self.assertFalse(self.cache.put(ARTICLE, self.page(fetched_at=self.now - 20, text=TEXT + " old")))
        self.assertFalse(self.cache.put(ARTICLE, self.page(fetched_at=self.now - 20, cache_policy=None)))
        self.assertEqual(self.cache.get(ARTICLE)["text"], TEXT)
        self.assertFalse(self.cache.put(ARTICLE, self.page(fetched_at=self.now - 5, cache_policy=None)))
        self.assertIsNone(self.cache.get(ARTICLE))

    def test_corrupt_record_is_a_miss(self):
        self.assertTrue(self.cache.put(ARTICLE, self.page()))
        path = next(self.cache.directory.glob("*.json"))
        record = json.loads(path.read_text())
        record["url"] = "http://localhost/private"
        path.write_text(json.dumps(record))
        self.assertIsNone(self.cache.get(ARTICLE))
