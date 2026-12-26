"""Клиент ISS: повторы, коды ответов, недоступность, кэш, частота, журнал, прокси, настройки."""

import json
import os
import ssl
import time
import unittest
import urllib.error
import urllib.request
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest import mock

import iss as iss_module
from iss import (CACHE_VERSION, DEFAULTS, MODULE_DIR, TTL_PRICE, TTL_REF, USER_AGENT, Iss,
                 IssError, IssUnexpected, RateLimiter, load_config)
from testkit import SH, Clock, Env, dead_port

QUOTE = f"{SH}/SBERP.json"


class Client(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.iss = self.env.iss()

    def tearDown(self):
        self.env.cleanup()

    def test_ok_meta_off_and_user_agent(self):
        r = self.iss.get("quote", QUOTE, {"iss.only": "securities,marketdata"})
        self.assertEqual(r.code, 200)
        self.assertFalse(r.cached)
        self.assertIn("securities", r.data)
        path, q, headers = self.env.fake.hits[0]
        self.assertEqual(path, QUOTE)
        self.assertEqual(q["iss.meta"], "off")
        self.assertEqual(headers.get("User-Agent"), USER_AGENT)
        self.assertIn("moex-data", USER_AGENT)

    def test_one_retry_on_5xx_then_ok(self):
        self.env.fake.data[QUOTE] = [(502, {"e": 1}), self.env.fake.data[QUOTE]]
        r = self.iss.get("quote", QUOTE)
        self.assertEqual(r.code, 200)
        self.assertEqual(self.env.fake.count(QUOTE), 2)

    def test_5xx_twice_gives_error_after_one_retry(self):
        self.env.fake.data[QUOTE] = (503, {"e": 1})
        with self.assertRaises(IssError) as c:
            self.iss.get("quote", QUOTE)
        self.assertEqual(c.exception.kind, "http")
        self.assertEqual(c.exception.code, 503)
        self.assertEqual(self.env.fake.count(QUOTE), 2)

    def test_no_retry_on_4xx(self):
        for code in (400, 403, 404, 429):
            self.env.fake.data[QUOTE] = (code, {"e": 1})
            before = self.env.fake.count(QUOTE)
            with self.assertRaises(IssError) as c:
                self.iss.get("quote", QUOTE, use_cache=False)
            self.assertEqual(c.exception.code, code)
            self.assertEqual(self.env.fake.count(QUOTE) - before, 1, code)

    def test_timeout_one_retry(self):
        self.env.fake.data[QUOTE] = "hang"
        cfg = dict(self.env.cfg, timeout_sec=1)
        iss = self.env.iss(cfg)
        t0 = time.monotonic()
        with self.assertRaises(IssError) as c:
            iss.get("quote", QUOTE)
        self.assertEqual(c.exception.kind, "timeout")
        self.assertEqual(self.env.fake.count(QUOTE), 2)
        self.assertLess(time.monotonic() - t0, 10)

    def test_timeout_then_ok(self):
        self.env.fake.data[QUOTE] = ["hang", self.env.fake.data[QUOTE]]
        iss = self.env.iss(dict(self.env.cfg, timeout_sec=1))
        r = iss.get("quote", QUOTE)
        self.assertIn("securities", r.data)
        self.assertEqual(self.env.fake.count(QUOTE), 2)

    def test_unavailable_no_retry_and_fail_fast(self):
        cfg = dict(self.env.cfg, iss_base=f"http://127.0.0.1:{dead_port()}/iss")
        iss = self.env.iss(cfg)
        with self.assertRaises(IssError) as c:
            iss.get("quote", QUOTE)
        self.assertEqual(c.exception.kind, "unavailable")
        self.assertIn("недоступен", str(c.exception))
        with self.assertRaises(IssError) as c2:          # минуту не стучимся зря
            iss.get("quote", f"{SH}/LKOH.json")
        self.assertIn("недоступен", str(c2.exception))
        log = (self.env.state / "iss.log").read_text()
        self.assertEqual(log.count("neterr"), 1)

    def test_unavailable_still_served_from_fresh_cache(self):
        self.iss.get("quote", QUOTE)
        self.env.fake.data[QUOTE] = (503, {})
        r = self.iss.get("quote", QUOTE)
        self.assertTrue(r.cached)

    def test_html_instead_of_json_is_unexpected(self):
        self.env.fake.data["/cci/x.json"] = (200, b"<html>only for subscribers</html>")
        with self.assertRaises(IssUnexpected) as c:
            self.iss.get("other", "/cci/x.json")
        self.assertIn("ISS ответил неожиданно", str(c.exception))
        self.assertIn("метод other", str(c.exception))
        self.assertIn("код 200", str(c.exception))

    def test_json_not_object_is_unexpected(self):
        self.env.fake.data["/x.json"] = (200, [1, 2])
        with self.assertRaises(IssUnexpected):
            self.iss.get("other", "/x.json")


class IssTLS(unittest.TestCase):
    URL = "https://iss.moex.com/iss/engines.json"

    def setUp(self):
        self.env = Env()
        self.addCleanup(self.env.cleanup)
        self.iss = self.env.iss(dict(self.env.cfg, iss_base=DEFAULTS["iss_base"]))

    def test_only_official_https_iss_uses_the_bundled_root(self):
        scoped = self.iss._opener_for(self.URL)
        context, = [h._context for h in scoped.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        root = ssl.PEM_cert_to_DER_cert(iss_module.ISS_ROOT_FILE.read_text("ascii").strip())
        self.assertEqual(context.get_ca_certs(binary_form=True), [root])
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertIs(self.iss._opener_for("https://ISS.MOEX.COM:443/iss/engines.json"), scoped)
        for url in ("https://iss.moex.com.example/iss/engines.json",
                    "https://other@iss.moex.com/iss/engines.json", "https://iss.moex.com:444/iss/engines.json",
                    "http://iss.moex.com/iss/engines.json", "https://iss.moex.com/another/path",
                    self.env.fake.base):
            with self.subTest(url=url):
                self.assertIs(self.iss._opener_for(url), self.iss.opener)

    def test_a_redirect_cannot_take_the_bundled_root_out_of_scope(self):
        scoped = self.iss._opener_for(self.URL)
        request = urllib.request.Request(self.URL)
        for location in ("https://example.com/iss/engines.json", "//example.com/iss/engines.json",
                         "http://iss.moex.com/iss/engines.json", "https://iss.moex.com:8443/iss/engines.json",
                         "/other/engines.json", "https://iss.moex.com/iss/%2e%2e/other/engines.json"):
            headers = Message()
            headers["Location"] = location
            with self.subTest(location=location), mock.patch.object(scoped, "open") as open_:
                with self.assertRaises(urllib.error.HTTPError) as failure:
                    scoped.error("http", request, BytesIO(), 302, "Found", headers)
                self.assertEqual(failure.exception.code, 302)
                failure.exception.close()
                open_.assert_not_called()
        headers = Message()
        headers["Location"] = "/iss/other.json"
        request.timeout = 1
        with mock.patch.object(scoped, "open") as open_:
            scoped.error("http", request, BytesIO(), 302, "Found", headers)
            self.assertEqual(open_.call_args.args[0].full_url, "https://iss.moex.com/iss/other.json")

    def test_missing_or_changed_root_fails_before_any_request(self):
        for missing in (True, False):
            root = self.env.root / ("missing.pem" if missing else "changed.pem")
            if not missing:
                der = bytearray(ssl.PEM_cert_to_DER_cert(iss_module.ISS_ROOT_FILE.read_text("ascii").strip()))
                der[-1] ^= 1
                root.write_text(ssl.DER_cert_to_PEM_cert(bytes(der)), encoding="ascii")
            with self.subTest(missing=missing), mock.patch.object(iss_module, "ISS_ROOT_FILE", root):
                with self.assertRaises(IssError) as failure:
                    self.iss.get("ping", "/engines.json", force=True)
                self.assertEqual(failure.exception.kind, "tls")
                self.assertEqual(self.iss.requests, 0)

    def test_tls_verification_failure_is_reported_without_fallback(self):
        scoped = self.iss._opener_for(self.URL)
        error = urllib.error.URLError(ssl.SSLCertVerificationError(1, "invalid certificate"))
        with mock.patch.object(scoped, "open", side_effect=error) as open_, \
                mock.patch.object(self.iss.opener, "open") as default_open:
            with self.assertRaises(IssError) as failure:
                self.iss.get("ping", "/engines.json")
        self.assertEqual(failure.exception.kind, "tls")
        self.assertIn("сертификат TLS", str(failure.exception))
        open_.assert_called_once()
        default_open.assert_not_called()
        self.assertIn("ping tls", (self.env.state / "iss.log").read_text())


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.iss = self.env.iss()

    def tearDown(self):
        self.env.cleanup()

    def test_repeat_call_uses_cache_and_expired_goes_to_network(self):
        self.iss.get("quote", QUOTE, ttl=TTL_PRICE)
        r = self.iss.get("quote", QUOTE, ttl=TTL_PRICE)
        self.assertTrue(r.cached)
        self.assertEqual(self.env.fake.count(QUOTE), 1)
        self.env.clock.advance(TTL_PRICE + 1)
        r = self.iss.get("quote", QUOTE, ttl=TTL_PRICE)
        self.assertFalse(r.cached)
        self.assertEqual(self.env.fake.count(QUOTE), 2)

    def test_reference_ttl_12h(self):
        p = "/securities/SBERP/dividends.json"
        self.iss.get("dividends", p, ttl=TTL_REF)
        self.env.clock.advance(11 * 3600)
        self.assertTrue(self.iss.get("dividends", p, ttl=TTL_REF).cached)
        self.env.clock.advance(3600 + 1)
        self.assertFalse(self.iss.get("dividends", p, ttl=TTL_REF).cached)
        self.assertEqual(self.env.fake.count(p), 2)

    def test_disk_cache_survives_restart(self):
        self.iss.get("quote", QUOTE)
        files = list((self.env.state / "cache").glob("*.json"))
        self.assertEqual(len(files), 1)
        raw = json.loads(files[0].read_text())
        self.assertEqual(raw["v"], CACHE_VERSION)
        fresh = self.env.iss()                        # новый процесс — та же state/
        self.assertTrue(fresh.get("quote", QUOTE).cached)
        self.assertEqual(self.env.fake.count(QUOTE), 1)

    def test_broken_cache_file_ignored(self):
        self.iss.get("quote", QUOTE)
        for f in (self.env.state / "cache").glob("*.json"):
            f.write_text("{битый")
        fresh = self.env.iss()
        self.assertFalse(fresh.get("quote", QUOTE).cached)
        self.assertEqual(self.env.fake.count(QUOTE), 2)

    def test_errors_not_cached(self):
        self.env.fake.data[QUOTE] = [(404, {}), self.env.fake.data[QUOTE]]
        with self.assertRaises(IssError):
            self.iss.get("quote", QUOTE)
        self.assertIn("securities", self.iss.get("quote", QUOTE).data)

    def test_stats(self):
        self.assertEqual(self.iss.cache.stats()["count"], 0)
        self.iss.get("quote", QUOTE)
        self.env.clock.advance(120)
        st = self.iss.cache.stats()
        self.assertEqual(st["count"], 1)
        self.assertAlmostEqual(st["newest_age"], 120, delta=1)

    def test_prune_old_files(self):
        self.iss.get("quote", QUOTE)
        f = next((self.env.state / "cache").glob("*.json"))
        old = time.time() - 3 * 86400
        os.utime(f, (old, old))
        self.assertEqual(self.iss.cache.prune(), 1)
        self.assertFalse(f.exists())


class RateLimit(unittest.TestCase):
    def test_two_per_second(self):
        c = Clock()
        lim = RateLimiter(clock=c.mono, sleep=c.sleep, min_interval=0.5, per_minute=120)
        for _ in range(5):
            lim.acquire()
        self.assertEqual(len(c.slept), 4)
        for s in c.slept:
            self.assertAlmostEqual(s, 0.5)

    def test_per_minute_window(self):
        c = Clock()
        lim = RateLimiter(clock=c.mono, sleep=c.sleep, min_interval=0.0, per_minute=3)
        start = c.mono()
        for _ in range(3):
            lim.acquire()
        self.assertEqual(c.slept, [])
        lim.acquire()                                   # 4-й — только через минуту после 1-го
        self.assertAlmostEqual(c.mono() - start, 60.0)

    def test_120_per_minute_never_exceeded(self):
        c = Clock()
        lim = RateLimiter(clock=c.mono, sleep=c.sleep)  # значения по умолчанию: 0.5 с и 120/мин
        stamps = []
        for _ in range(300):
            lim.acquire()
            stamps.append(c.mono())
        for i in range(len(stamps)):
            in_window = [t for t in stamps if stamps[i] <= t < stamps[i] + 60]
            self.assertLessEqual(len(in_window), 120)
        for a, b in zip(stamps, stamps[1:]):
            self.assertGreaterEqual(b - a, 0.5 - 1e-9)

    def test_too_long_wait_is_error(self):
        c = Clock()
        lim = RateLimiter(clock=c.mono, sleep=c.sleep, min_interval=0.0, per_minute=2, max_wait=10)
        lim.acquire()
        lim.acquire()
        with self.assertRaises(IssError) as e:
            lim.acquire()
        self.assertEqual(e.exception.kind, "rate")

    def test_shared_between_processes_via_state_file(self):
        env = Env()
        try:
            c = Clock()
            path = env.state / "rate.json"
            env.state.mkdir(parents=True, exist_ok=True)
            a = RateLimiter(clock=c.mono, sleep=c.sleep, path=path)
            b = RateLimiter(clock=c.mono, sleep=c.sleep, path=path)   # как второй tools.py
            a.acquire()
            b.acquire()
            self.assertEqual(c.slept, [0.5])
            a.acquire()
            self.assertEqual(c.slept, [0.5, 0.5])
            self.assertEqual(len(json.loads(path.read_text())), 3)
        finally:
            env.cleanup()

    def test_shared_file_broken_or_from_before_reboot(self):
        env = Env()
        try:
            c = Clock()
            env.state.mkdir(parents=True, exist_ok=True)
            path = env.state / "rate.json"
            path.write_text("{битый")
            RateLimiter(clock=c.mono, sleep=c.sleep, path=path).acquire()
            self.assertEqual(c.slept, [])
            path.write_text(json.dumps([c.mono() + 5000] * 200))      # отметки «из будущего»
            RateLimiter(clock=c.mono, sleep=c.sleep, path=path).acquire()
            self.assertEqual(c.slept, [])
        finally:
            env.cleanup()

    def test_default_client_limiter_is_shared_file(self):
        env = Env()
        try:
            iss = Iss(env.cfg, env.state)
            self.assertEqual(iss.limiter.path, env.state / "rate.json")
            self.assertEqual((iss.limiter.min_interval, iss.limiter.per_minute), (0.5, 120))
        finally:
            env.cleanup()

    def test_client_uses_limiter(self):
        env = Env()
        try:
            iss = env.iss(limiter=env.limiter(min_interval=0.5, per_minute=120))
            iss.get("quote", QUOTE)
            iss.get("quote", f"{SH}/LKOH.json")
            iss.get("quote", f"{SH}/X5.json")
            self.assertEqual(len(env.clock.slept), 2)
            self.assertTrue(all(0 < s <= 0.5 for s in env.clock.slept))
        finally:
            env.cleanup()


class JournalAndProxy(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def test_journal_has_only_method_code_time(self):
        iss = self.env.iss()
        iss.get("quote", QUOTE)
        self.env.fake.data[f"{SH}/LKOH.json"] = (404, {})
        with self.assertRaises(IssError):
            iss.get("quote", f"{SH}/LKOH.json")
        lines = (self.env.state / "iss.log").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d quote 200 \d+ms try1$")
        self.assertRegex(lines[1], r" quote 404 ")
        text = "\n".join(lines)
        for leak in ("SBERP", "LKOH", "127.0.0.1", "http", "Сбербанк", "297"):
            self.assertNotIn(leak, text)

    def test_env_proxy_ignored_by_default(self):
        bad = f"http://127.0.0.1:{dead_port()}"
        with mock.patch.dict(os.environ, {"http_proxy": bad, "HTTP_PROXY": bad, "https_proxy": bad,
                                          "HTTPS_PROXY": bad, "no_proxy": "", "NO_PROXY": ""}):
            iss = self.env.iss()
            self.assertIn("securities", iss.get("quote", QUOTE).data)

    def test_config_proxy_used(self):
        cfg = dict(self.env.cfg, iss_base="http://iss.example.invalid/iss",
                   proxy=f"http://127.0.0.1:{self.env.fake.port}")
        iss = self.env.iss(cfg)
        self.assertIn("securities", iss.get("quote", QUOTE).data)   # дошло через «прокси»
        self.assertEqual(self.env.fake.count(QUOTE), 1)


class Config(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.cleanup()

    def write(self, obj) -> Path:
        p = self.env.root / "config.json"
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        return p

    def test_shipped_config_only_tickers_no_amounts(self):
        raw = json.loads((MODULE_DIR / "config.example.json").read_text())
        self.assertEqual(set(raw), {"iss_base", "proxy", "timeout_sec", "tickers"})
        self.assertEqual(DEFAULTS["tickers"], [])
        self.assertEqual(raw["tickers"], ["DEMO"])
        for t in raw["tickers"]:
            self.assertIsInstance(t, str)
            self.assertRegex(t, r"^[A-Z0-9]+$")
        numbers = []

        def walk(x):
            if isinstance(x, bool):
                return
            if isinstance(x, (int, float)):
                numbers.append(x)
            elif isinstance(x, dict):
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk({k: v for k, v in raw.items() if k != "timeout_sec"})
        self.assertEqual(numbers, [])
        text = json.dumps(raw, ensure_ascii=False).lower()
        for word in ("qty", "amount", "count", "price", "sum", "value", "account", "кол", "сумм"):
            self.assertNotIn(word, text)
        cfg = load_config(MODULE_DIR / "config.example.json")
        self.assertEqual(cfg["problems"], [])

    def test_tickers_with_quantities_are_dropped(self):
        cfg = load_config(self.write({"tickers": ["sberp", {"secid": "LKOH", "qty": 10}, 15,
                                                  "LKOH", "LKOH", "bad ticker!"]}))
        self.assertEqual(cfg["tickers"], ["SBERP", "LKOH"])
        self.assertTrue(any("без количеств" in p for p in cfg["problems"]))
        self.assertNotIn("10", " ".join(cfg["problems"]))

    def test_unknown_keys_ignored(self):
        cfg = load_config(self.write({"portfolio": {"SBERP": 1000}, "tickers": ["SBERP"]}))
        self.assertNotIn("portfolio", cfg)
        self.assertTrue(any("неизвестный ключ" in p for p in cfg["problems"]))
        self.assertNotIn("1000", " ".join(cfg["problems"]))

    def test_bad_values_fall_back(self):
        cfg = load_config(self.write({"iss_base": "file:///etc/passwd", "proxy": "socks://x",
                                      "timeout_sec": 999, "tickers": "SBERP"}))
        self.assertEqual(cfg["iss_base"], DEFAULTS["iss_base"])
        self.assertEqual(cfg["proxy"], "")
        self.assertEqual(cfg["timeout_sec"], 15)
        self.assertEqual(cfg["tickers"], DEFAULTS["tickers"])
        self.assertEqual(len(cfg["problems"]), 4)

    def test_broken_or_missing_file(self):
        self.assertEqual(load_config(self.write("{битый"))["iss_base"], DEFAULTS["iss_base"])
        self.assertEqual(load_config(self.env.root / "nope.json")["problems"], [])

    def test_default_has_no_proxy(self):
        self.assertEqual(DEFAULTS["proxy"], "")
        self.assertEqual(DEFAULTS["iss_base"], "https://iss.moex.com/iss")


if __name__ == "__main__":
    unittest.main()
