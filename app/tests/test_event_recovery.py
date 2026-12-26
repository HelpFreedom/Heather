"""Состояние очередей и поиска при смене хода, обрыве и повторном открытии SQLite."""
import asyncio
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from heather import activity, attention, claude, config, history, intent, modules, recall, reminders
from heather.store import Store
from tests.fakecore import make_core


class Persisted(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = home / "test.db"
        self.enterContext(patch.object(config, "HOME", home))
        self.enterContext(patch.object(modules, "installed", return_value=[]))
        self.core = self.reopen()
        self.db = self.core.store

    def reopen(self):
        db = Store(self.path)
        self.addCleanup(db._db.close)
        c = make_core(store=db, _backlog=db.pending_replies(), _recovered=asyncio.Event(),
                      session_ctx=0, bubble_timer=None, on_phone=True, run_turn=AsyncMock(return_value=""))
        c._recovered.set()
        c.autorun._arm = Mock()
        return c

    @staticmethod
    def timer(*keys):
        return dict(op="event", module="heather-timers", kind="timer", text="Таймеры",
                    timers=[dict(key=k, text="Напоминание-" + k) for k in keys])

    async def test_timer_recovered_after_ack_and_repeated_batch(self):
        c = self.core
        tasks = []
        c.spawn = lambda coro: tasks.append(asyncio.create_task(coro))
        async with c.turn_lock:
            self.assertTrue((await c._ctl(self.timer("one")))["ok"])
            self.assertTrue((await c._ctl(self.timer("one")))["ok"])
            self.assertTrue((await c._ctl(self.timer("one", "two")))["ok"])
            await asyncio.sleep(0)
            self.assertEqual(len(tasks), 2)
            self.assertFalse(c.run_turn.called)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        c = self.reopen()
        for source in ("initiative", "followup"):
            c.store.add_message("heather", "Тест", source=source)
        self.assertTrue(c.contact_limit_reached())
        c.mode = "silence"
        await c._resume_queue()
        c.run_turn.assert_awaited_once()
        text = c.run_turn.call_args.args[0]
        for key in ("one", "two"):
            self.assertEqual(text.count("Напоминание-" + key), 1)
        self.assertEqual(c.run_turn.call_args.kwargs["source"], "duty")
        self.assertEqual(self.db.pending_timers(), [])
        self.assertEqual(self.db.accept_timers([("two", "другая отметка опоздания")]), [])

    async def test_no_second_execution_after_uncertain_action_or_publication(self):
        self.db.accept_timers([("a", "Проверка состояния"), ("b", "Опубликовано")])
        self.db.start_timers(["a", "b"])
        self.core._publish_heather("Готово", source="duty", timer_keys=["b"])
        self.assertFalse(self.core._publish_heather("Повтор", source="duty", timer_keys=["b"]))
        for _ in range(2):
            c = self.reopen()
            await c._resume_queue()
            c.run_turn.assert_not_awaited()
        messages = self.db.messages()
        self.assertEqual(len(messages), 2)
        self.assertIn("Проверка состояния", messages[-1]["text"])
        self.assertEqual(self.db.pending_timers(), [])

    async def test_events_have_independent_retries(self):
        calls = []
        c = self.core
        c._header = lambda: ""

        async def run(text, source):
            key = text.strip().splitlines()[0].split("] ")[1]
            calls.append(key)
            if calls == ["A", "A"]:
                await c.duty("mod", "[duty] B")
            c.turn_failed = calls.count(key) == 1
            c.turn_used_tool = False
            return ""

        c.run_turn = run
        with patch.object(attention, "DUTY_RETRY", 0):
            await c.duty("mod", "[duty] A")
        self.assertEqual(calls, ["A", "A", "B", "B"])

    async def test_unexpected_turn_error_does_not_drop_a_later_timer(self):
        c, db = self.core, self.db
        calls = []
        async def run(text, source, *, timer_keys):
            calls.append(timer_keys)
            if timer_keys == ["a"]:
                await c.duty("heather-timers", "", timers=db.accept_timers([("b", "Позже")]))
                raise RuntimeError("Сбой после действия")
            return ""
        c.run_turn = run
        with self.assertLogs(level="ERROR"):
            await c.duty("heather-timers", "", timers=db.accept_timers([("a", "Вначале")]))
        self.assertEqual(calls, [["a"], ["b"]])
        self.assertIn("Вначале", db.last_message()["text"])
        self.assertEqual(db.pending_timers(), [])

    async def test_retry_budget_survives_restart(self):
        self.db.accept_timers([("a", "Не повторять бесконечно")])
        self.db.start_timers(["a"])
        self.db.finish_timers(["a"], retry=True)
        c = self.reopen()
        c.turn_failed = True
        with patch.object(attention, "DUTY_RETRY", 0):
            await c._resume_queue()
        c.run_turn.assert_awaited_once()
        self.assertEqual(self.db.pending_timers(), [])
        self.assertEqual(self.db.last_message()["role"], "note")

    async def test_while_summarizing_same_timestamp_is_not_lost_or_duplicated(self):
        c, db = self.core, self.db
        now = 1800000000
        db.set("last_sleep", now - 5*3600)
        db.add_message("user", "До сводки", ts=now)
        c.last_activity = now
        c.commit = c._backup_db = c._note_oneshot = Mock()
        tasks = []

        async def model(task, **kwargs):
            tasks.append(task)
            if len(tasks) == 1:
                db.add_message("user", "Между сводками", ts=now)
                db.add_event("back", ts=now)
                clock.return_value = now + 40
            return {"text": "ok"}

        self.enterContext(patch.object(config, "DEV", False))
        self.enterContext(patch.object(history.memlint, "lint", return_value=[]))
        self.enterContext(patch.object(history.memlint, "budget_text", return_value=""))
        self.enterContext(patch.object(history.prompts, "chat_system", return_value="stub"))
        self.enterContext(patch.object(claude, "oneshot", side_effect=model))
        clock = self.enterContext(patch.object(history.time, "time", return_value=now))
        await c.maybe_sleep("тест")
        self.assertEqual(db.get("last_sleep"), now)
        c.store = self.reopen().store
        self.assertEqual(len(c.store.diary_snapshot(now)["events"]), 1)
        clock.return_value = now + 4*3600
        await c.maybe_sleep("снова")
        self.assertEqual(len(tasks), 2)
        self.assertIn("До сводки", tasks[0])
        self.assertNotIn("Между сводками", tasks[0])
        self.assertNotIn("До сводки", tasks[1])
        self.assertIn("Между сводками", tasks[1])

    def test_calendar_tomorrow_is_scoped_to_condition(self):
        ts = datetime(2026, 12, 26, 12).timestamp()
        self.db.work.enqueue(self.db.add_message("user", "Собери список", ts=ts-60)["id"])
        for q in ("Если к вечеру дело не готово, напомни перенести встречу на завтра",
                  "Напомни перенести встречу на завтра, если к вечеру дело не готово",
                  "Если завтра к вечеру дело не готово, напомни про список"):
            self.assertTrue(reminders.command(self.core, self.db.add_message("user", q, ts=ts)))
        entries = reminders.pending(self.db)
        self.assertEqual([datetime.fromtimestamp(r["due"]).day for r in entries], [26, 26, 27])
        self.assertIn("26.12", entries[1]["label"])
        self.assertIn("27.12", entries[2]["label"])
        reminders.trigger(self.core, "tick", now=ts+6*3600)
        self.assertEqual(len(reminders.pending(self.db)), 1)

    def test_search_rebuild_and_backup_path(self):
        self.db.add_message("user", "Ёлочка КЛАВИАТУРА")
        first = self.db.add_message("user", "🎄 ёлочка")["id"]
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                DROP TRIGGER messages_fts_ai;
                DROP TRIGGER messages_fts_ad;
                DROP TRIGGER messages_fts_au;
                DROP TABLE messages_fts;
                DROP VIEW messages_lex;
                CREATE VIRTUAL TABLE messages_fts USING fts5(text, content='messages',content_rowid='id');
                INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
            """)
        store = self.reopen().store
        self.assertTrue(store.fts)
        for fts in (True, False):
            store.fts = fts
            for term in ("елочка", "Ёлочка", "ёлочка мандарин"):
                self.assertEqual(len(store.search_messages(recall.stems(term))), 2)
            matches = store.search_messages(recall.stems("ёлочка клавиатура"))
            self.assertEqual([m["id"] for m in matches], [1, first])
        store.fts = True
        store.delete_message(first)
        store.add_message("user", "ёлочка", ts=123)
        store.delete_range(120, 124)
        self.assertEqual(len(store.search_messages(["ёло"])), 1)

    def test_empty_correction_and_malformed_number_never_change_a_job(self):
        for text in ("Уточнение?", "Поправка:", "Уточнение к поручению №32:",
                     "Уточнение №0: текст", "Уточнение к заданию №3а: текст"):
            self.assertEqual(intent.classify(text), "chat", text)
        self.assertEqual(intent.paused_revision("Уточнение к заданию №32: текст"), 32)

    async def test_paused_correction_and_ambiguous_target(self):
        auto, db = self.core.autorun, self.db
        for q in ("Сравни мониторы", "Сравни колонки"):
            mid = db.add_message("user", q)["id"]
            db.work.enqueue(mid)
            db.work.change(mid, "paused")
            if q.endswith("мониторы"):
                first = mid
                await self.core.user_message("Уточнение: матовый экран", [])
        await self.core.user_message("Уточнение: только местные", [])
        self.assertIn("номер", db.last_message()["text"])
        await self.core.user_message(f"Уточнение к поручению №{mid}: со стойкой", [])
        self.assertIn("со стойкой", db.work.details(mid)["goal"])
        self.assertNotIn("местные", db.work.details(first)["goal"])
        self.assertFalse(auto.on)
        self.core.run_turn.assert_not_called()
        self.assertTrue(self.reopen().autorun.jobs.control("resume", first))
        self.assertIn("матовый", db.work.details(first)["goal"])

    def test_jobs_second_page_and_clamp(self):
        for i in range(21):
            mid = self.db.add_message("user", f"В очередь: дело {i}")["id"]
            self.db.work.enqueue(mid)
        first = activity.snapshot(self.core)
        last = activity.snapshot(self.core, 20)
        self.assertEqual((first["jobs_total"], len(first["jobs"])), (21, 20))
        self.assertEqual([m["id"] for m in last["jobs"]], [21])
        self.db.work.change(1, "cancelled")
        page = activity.snapshot(self.core, 20)
        self.assertEqual((page["jobs_total"], page["jobs_offset"]), (20, 0))
        self.assertEqual(page["jobs"][-1]["id"], 21)
