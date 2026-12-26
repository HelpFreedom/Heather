"""Лимиты Z.ai и счётчики конкретного клиента. Проверки без сети и секретов."""
import asyncio
import json
import tempfile
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from heather import activity, config, modules, quota
from heather.store import Store
from tests.fakecore import make_core


def sample():
    return {"success": True, "code": 200, "data": {"limits": [
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 17, "remaining": 49364,
         "currentValue": 10635, "usage": 60000, "nextResetTime": int(time.time() + 86400) * 1000},
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 3, "remaining": 11631,
         "currentValue": 368, "usage": 12000, "nextResetTime": int(time.time() + 300) * 1000},
        {"type": "TIME_LIMIT", "percentage": 25}, {"type": "OTHER", "unit": 3, "number": 5}
    ]}}


class Quota(unittest.IsolatedAsyncioTestCase):
    def test_fixed_provider(self):
        for url, active in (("https://api.z.ai/api/anthropic", True), ("http://api.z.ai", False),
                            ("https://api.z.ai.bad.example", False), ("", False)):
            with patch.object(config, "BACKEND", {"env":{"ANTHROPIC_BASE_URL": url}}), \
                    patch.object(config, "DEV", False):
                self.assertEqual(quota.enabled(), active)

    def test_request_and_redirect(self):
        with patch.object(config, "load_secrets", return_value={"ZAI_AUTH_TOKEN":"test-private"}), \
                patch.object(quota.http.client, "HTTPSConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(sample()).encode()
            rows = quota._fetch()
            self.assertEqual(connect.call_args.args[0], "api.z.ai")
            self.assertEqual(connection.request.call_args.args, ("GET", "/api/monitor/usage/quota/limit"))
            self.assertEqual([r["percent"] for r in rows], [3, 17])
            self.assertEqual(rows[0]["remaining"], 11631)
            self.assertNotIn("test-private", str(rows))
            response.status = 302
            self.assertFalse(quota._fetch())
            self.assertEqual(connect.call_count, 2)

    def test_bad_response_and_token_plans(self):
        for data in ({}, [], {"data": {"limits": ["invalid", {}, {"type": []}]}},
                     dict(sample(), success=False), dict(sample(), code=403)):
            self.assertEqual(quota.parse(data), [])
        limits = [dict(type="TOKENS_LIMIT", unit=6, number=1, percentage=p)
                  for p in (None, -1, True, 101, float("nan"), "0", 0, 100)]
        rows = quota.parse({"data": {"limits": limits}})
        self.assertEqual([r["percent"] for r in rows], [0, 100])
        self.assertEqual(rows[0]["unit"], "токенов")
        self.assertNotIn("remaining", rows[0])

    async def test_refresh_and_expiry(self):
        m = quota.Monitor()
        self.assertEqual(m.snapshot()["state"], "loading")
        with patch.object(quota, "_fetch", return_value=quota.parse(sample())) as fetch:
            await asyncio.gather(*(m.refresh() for _ in range(5)))
            fetch.assert_called_once()
            self.assertIn("5 ч 3%", quota.describe(m.snapshot()))
            with patch.object(quota.time, "time", return_value=time.time()+305):
                self.assertEqual(m.snapshot()["state"], "loading")
                fetch.side_effect = OSError("private")
                await m.refresh()
                self.assertEqual(m.snapshot(), {"state": "unavailable"})
                self.assertNotIn("%", quota.describe(m.snapshot()))
                self.assertFalse(await m.refresh())
                self.assertEqual(fetch.call_count, 2)
            m.until = 0
            fetch.side_effect = None
            await m.refresh()
            self.assertEqual(m.snapshot()["state"], "ready")

    async def test_shared_actual_limits_separate_from_local_usage(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = Store(tmp / "test.db")
        self.addCleanup(store._db.close)
        core = make_core(store=store, session_ctx=12345, quota_monitor=quota.Monitor())
        self.enterContext(patch.object(modules, "installed", return_value=[]))
        store.add_usage("sleep", "test", inp=40, cw=1, cr=4000000, out=5)
        with patch.object(quota, "_fetch", return_value=quota.parse(sample())) as fetch:
            state = (await core._ctl({"op": "activity"}))["result"]
            self.assertEqual(state["categories"]["Сон"], 4000046)
            self.assertEqual(state["cached"]["Сон"], 4000000)
            self.assertEqual(state["quota"]["limits"][0]["percent"], 3)
            self.assertEqual(core.ui.pushed[-1]["session_tokens"], 12345)
            self.assertIn("Неделя 17%", core.ui.pushed[-1]["text"])
            report = (await core._ctl({"op":"usage"}))["result"]
            self.assertIn("11 631 из 12 000", report)
            self.assertIn("4 000 000", report)
            self.assertNotIn("взвешенно", report)
            fetch.assert_called_once()
        core.quota_monitor = None
        self.assertIsNone(activity.snapshot(core)["quota"])
        core._push_usage()
        self.assertNotIn("Z.ai", core.ui.pushed[-1]["text"])
