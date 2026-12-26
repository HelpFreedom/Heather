"""MCP-сервер: протокол JSON-RPC и три инструмента."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import timers as T
from testkit import BASE, Clock, cfg
from tools import TOOLS, Server


class TestTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.enabled = True
        self.store = T.Store(Path(self.tmp.name) / "state", clock=self.clock)
        self.srv = Server(self.store, clock=self.clock, config=lambda: cfg(self.enabled)())
        self.n = 0

    def tearDown(self):
        self.tmp.cleanup()

    def rpc(self, method, params=None):
        self.n += 1
        out = self.srv.respond(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method,
                                           "params": params or {}}))
        return json.loads(out)

    def call(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return r["content"][0]["text"], r["isError"]

    def test_protocol(self):
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]
        self.assertEqual(r["serverInfo"]["name"], "heather-timers")
        self.assertIn("tools", r["capabilities"])
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["set_timer", "list_timers", "cancel_timer"])
        self.assertEqual(self.rpc("ping")["result"], {})
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)
        self.assertIsNone(self.srv.respond(json.dumps({"jsonrpc": "2.0",
                                                       "method": "notifications/initialized"})))
        self.assertIsNone(self.srv.respond("   "))
        self.assertEqual(json.loads(self.srv.respond("{мусор"))["error"]["code"], -32700)
        for t in TOOLS:
            self.assertRegex(t["description"], "[а-я]")

    def test_set_list_cancel(self):
        text, err = self.call("set_timer", note="спросить хозяина, как идёт парсер", in_minutes=40)
        self.assertFalse(err, text)
        self.assertIn("Таймер t1 поставлен", text)
        self.assertIn("сегодня в 14:45:00", text)
        self.assertIn("10.11.2026 14:45:00", text)
        self.assertIn("через 40 минут", text)
        text, err = self.call("set_timer", note="проверь логи", at_time="09:00")
        self.assertFalse(err, text)
        self.assertIn("завтра в 09:00:00", text)
        text, _ = self.call("list_timers")
        self.assertIn("Активные таймеры (2 из 20)", text)
        self.assertLess(text.index("t1"), text.index("t2"))
        self.assertIn("«спросить хозяина, как идёт парсер»", text)
        text, err = self.call("cancel_timer", id="t1")
        self.assertFalse(err)
        self.assertIn("t1", text)
        text, err = self.call("cancel_timer", id="t1")
        self.assertTrue(err)
        self.assertIn("Активные: t2", text)

    def test_schema_has_dated_fields(self):
        tool = next(t for t in self.rpc("tools/list")["result"]["tools"] if t["name"] == "set_timer")
        props = tool["inputSchema"]["properties"]
        self.assertEqual(props["in_days"]["maximum"], 60)
        self.assertEqual(props["in_days"]["type"], "integer")
        self.assertIn("ГГГГ-ММ-ДД", props["at_date"]["description"])
        self.assertIn("at_date", tool["description"])
        self.assertIn("in_days", tool["description"])

    def test_dated_set_list_cancel(self):
        text, err = self.call("set_timer", note="к дате", at_date="2026-11-20", at_time="10:00")
        self.assertFalse(err, text)
        self.assertIn("Таймер t1 поставлен: сработает 20.11.2026 (пт) в 10:00:00", text)
        self.assertIn("через 9 дней 19 ч", text)
        self.assertEqual(text.count("20.11.2026"), 1)                # дата не повторяется
        text, err = self.call("set_timer", note="послезавтра утром", in_days=2, at_time="09:00")
        self.assertFalse(err, text)
        self.assertIn("послезавтра в 09:00:00", text)
        text, err = self.call("set_timer", note="через сутки", in_minutes=1440)
        self.assertFalse(err, text)
        self.assertIn("через 1 день", text)
        text, _ = self.call("list_timers")
        self.assertIn("Активные таймеры (3 из 20)", text)
        self.assertLess(text.index("t3"), text.index("t2"))         # по сроку, а не по номеру
        self.assertLess(text.index("t2"), text.index("t1"))
        self.assertIn("- t1 — 20.11.2026 (пт) в 10:00 (через 9 дней 19 ч): «к дате»", text)
        self.assertIn("- t2 — послезавтра в 09:00", text)
        text, err = self.call("cancel_timer", id="t1")
        self.assertFalse(err, text)
        self.assertIn("Таймер t1 (20.11.2026 (пт) в 10:00) отменён", text)
        text, _ = self.call("list_timers")
        self.assertNotIn("к дате", text)
        self.assertIn("послезавтра утром", text)

    def test_dated_refusals_are_errors(self):
        for args in ({"note": "x", "at_date": "2026-11-20"},
                     {"note": "x", "at_date": "2027-01-10", "at_time": "10:00"},
                     {"note": "x", "at_date": "2026-11-09", "at_time": "10:00"},
                     {"note": "x", "at_date": "31.12.2026", "at_time": "10:00"},
                     {"note": "x", "in_days": 61}, {"note": "x", "in_days": 0},
                     {"note": "x", "in_days": 1, "in_minutes": 5}):
            with self.subTest(args=args):
                text, err = self.call("set_timer", **args)
                self.assertTrue(err, text)
        self.assertEqual(self.store.read()["timers"], [])

    def test_refusals_are_errors(self):
        for args in ({"note": "x", "in_minutes": 0.5}, {"note": "x"}, {"in_minutes": 5},
                     {"note": "x", "at_time": "25:00"}, {"note": "я" * 301, "in_minutes": 5}):
            with self.subTest(args=args):
                text, err = self.call("set_timer", **args)
                self.assertTrue(err)
        text, err = self.call("unknown_tool")
        self.assertTrue(err)

    def test_disabled(self):
        self.call("set_timer", note="до выключения", in_minutes=5)
        self.enabled = False
        text, err = self.call("set_timer", note="x", in_minutes=5)
        self.assertTrue(err)
        self.assertIn("выключен", text)
        text, err = self.call("list_timers")
        self.assertFalse(err)
        self.assertIn("выключен", text)
        self.assertIn("до выключения", text)
        self.assertFalse(self.call("cancel_timer", id="t1")[1])

    def test_list_overdue_and_fired(self):
        self.call("set_timer", note="первая заметка", in_minutes=1)
        self.call("set_timer", note="вторая", in_minutes=2)
        T.mark_fired(self.store, ["t1"], BASE + 60)
        self.clock.t = BASE + 300
        text, _ = self.call("list_timers")
        self.assertIn("ждёт отправки", text)
        self.assertNotIn("первая заметка", text)
        text, _ = self.call("list_timers", include_fired=True)
        self.assertIn("Сработавшие за сутки", text)
        self.assertIn("«первая заметка»", text)


if __name__ == "__main__":
    unittest.main()
