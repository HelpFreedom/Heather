"""Проверки восстановления контекста и статистики."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from heather import brain, claude, prompts
from heather.store import Store
from tests.fakecore import make_core


def talk(core, n=6, ts=None):
    ts = ts or time.time()
    for i in range(n):
        core.store.add_message("user" if i % 2 == 0 else "heather", f"реплика {i}", ts=ts + i)


class RotateFlagTest(unittest.IsolatedAsyncioTestCase):
    async def test_flag_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "h.db")
            a = make_core(store=store, sleeping=False)
            store.set("session_id", "old")
            a._mark_rotate("после сна")
            # «перезапуск»: новое ядро, та же база
            b = make_core(store=Store(Path(d) / "h.db"), sleeping=False)

            async def no_note():
                return None
            b._ensure_handoff = no_note
            await b._rotate_if_needed()
            self.assertIsNone(b.store.get("session_id"))
            self.assertIsNone(b.store.get(brain.ROTATE_KEY))
            self.assertFalse(b.restart_chat)          # процесс погашен, флаг снят

    async def test_no_flag_no_change(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        await core._rotate_if_needed()
        self.assertEqual(core.store.get("session_id"), "s1")

    async def test_rotation_survives_failed_note(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        core._mark_rotate("проверка")

        async def boom():
            raise RuntimeError("нет связи")
        core._ensure_handoff = boom
        await core._rotate_if_needed()
        self.assertIsNone(core.store.get("session_id"))


class SessionTickTest(unittest.IsolatedAsyncioTestCase):
    def core(self, ctx, quiet):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        core.store.set("session_started", time.time() - 20 * 3600)
        talk(core, ts=time.time() - quiet - 10)
        core.store.msgs[-1]["ts"] = time.time() - quiet
        core.session_ctx = ctx
        core.notes = 0

        async def note():
            core.notes += 1
        core._ensure_handoff = note
        return core

    async def marked(self, ctx, quiet):
        core = self.core(ctx, quiet)
        await core._session_tick()
        return core.store.get(brain.ROTATE_KEY), core.notes

    async def test_small_and_recent_stays(self):
        self.assertEqual(await self.marked(80_000, 30), (None, 0))

    async def test_soft_needs_long_pause(self):
        self.assertEqual((await self.marked(160_000, 60))[0], None)
        why, notes = await self.marked(160_000, 700)
        self.assertIn("контекст", why)
        self.assertEqual(notes, 1)

    async def test_hard_needs_short_pause(self):
        self.assertIsNone((await self.marked(260_000, 30))[0])
        self.assertIn("контекст", (await self.marked(260_000, 130))[0])

    async def test_twice_hard_at_once(self):
        self.assertIn("контекст", (await self.marked(510_000, 5))[0])

    async def test_long_silence(self):
        self.assertIn("молчали", (await self.marked(60_000, 5 * 3600))[0])

    async def test_empty_session_not_rotated(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        talk(core, ts=time.time() - 9 * 3600)
        core.store.set("session_started", time.time() - 60)      # начата после всех реплик
        core.session_ctx = 0
        await core._session_tick()
        self.assertIsNone(core.store.get(brain.ROTATE_KEY))

    async def test_busy_turn_is_left_alone(self):
        core = self.core(600_000, 5)
        async with core.turn_lock:
            await core._session_tick()
        self.assertIsNone(core.store.get(brain.ROTATE_KEY))


class HandoffTest(unittest.IsolatedAsyncioTestCase):
    async def test_cutover_is_atomic_and_old_decisions_follow_real_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Store(Path(tmp) / "history.db")
            self.addCleanup(db._db.close)
            core = make_core(store=db, sleeping=False)
            first = db.add_message("user", "Договорились встретиться в пятницу")
            for i in range(17):
                db.add_message("user", "Реплика")
                db.add_message("heather", "Ответ")
            self.assertIn("пятницу", core._session()[2])
            db.delete_message(first["id"])
            db.set("session_id", None)
            sid, _, prompt = core._session()
            self.assertNotIn("пятницу", prompt)
            core.turn_practical_message = db.add_message("user", "Невыполненный запрос")["id"]
            save = db._set
            def fail(key, value):
                if key == "session_id":
                    raise OSError("disk full")
                save(key, value)
            with mock.patch.object(db, "_set", fail), self.assertRaises(OSError):
                await core._discard_filtered_session()
            self.assertEqual(db.get("session_id"), sid)
            self.assertIsNone(db.get(brain.FILTERED_AT_KEY))
            self.assertIsNone(db.get(brain.RECOVERY_IDS_KEY))

    async def test_filtered_session_starts_with_only_new_context(self):
        core = make_core(sleeping=False)
        before = time.time() - 60
        core.store.set("session_id", "old")
        core.store.set(brain.HANDOFF_KEY, {"sid": "old", "ts": before, "text": "старая заметка"})
        core.store.set(brain.WAKES_KEY, [{"ts": before, "reason": "старый повод"}])
        core.store.add_message("user", "старый запрос", ts=before)

        await core._discard_filtered_session()
        core.store.add_message("user", "новый вопрос")

        sid, resume, system = core._session()
        self.assertNotEqual(sid, "old")
        self.assertFalse(resume)
        self.assertIn("новый вопрос", system)
        self.assertNotIn("старая заметка", system)
        self.assertNotIn("старый запрос", system)
        self.assertNotIn("старый запрос", "\n".join(core._recent_talk(time.time())))
        self.assertNotIn("старый повод", core.wakes_text())
        self.assertEqual(len(core.store.messages()), 2)

    async def test_filtered_image_keeps_only_previous_dialogue_across_restart(self):
        from tests.test_service_reply import fake_chat
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chat.db"
            db = Store(path)
            self.addCleanup(db._db.close)
            core = make_core(sleeping=False, store=db)
            db.set("session_id", "original")
            db.add_message("user", "Договорились встретиться в среду.")
            db.add_message("heather", "В среду у театра. [img:tmp/gen/old.png|тест]",
                           [{"path": "/private/pre.jpg", "name": "pre.jpg"}])
            filtered = db.add_message("user", "Открой вложение example.jpg",
                                      [{"path": "/private/example.jpg", "name": "example.jpg"}])
            events = [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "read-image", "name": "Read", "input": {"file_path": "/private/example.jpg"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "read-image",
                    "content": [{"type": "image", "source": {"data": "dummy-test-bytes"}}]}]}},
                {"type": "result", "is_error": True, "result": 'API Error: 400 {"error":{"code":"1301"}}'}]
            core.chat = fake_chat(events)
            core.chat.stop = mock.AsyncMock()
            core._ensure_chat = mock.AsyncMock(return_value=core.chat)
            with self.assertLogs("heather.brain", level="ERROR"):
                await core.run_turn(filtered["text"], "chat", msg_id=filtered["id"])
            core._ensure_chat.assert_awaited_once()
            self.assertIsNone(db.get("session_id"))
            self.assertEqual(db.message(filtered["id"])["attachments"][0]["name"], "example.jpg")
            self.assertNotIn("в среду", str(db.get(brain.RECOVERY_IDS_KEY)))
            other_db = Store(path)
            self.addCleanup(other_db._db.close)
            other = make_core(store=other_db, sleeping=False)
            diary = other._day_raw(0)
            self.assertIn("В среду у театра", diary)
            self.assertNotIn("Открой вложение", diary)
            self.assertNotIn("example.jpg", diary)
            sid, resume, prompt = other._session()
            self.assertFalse(resume)
            self.assertNotEqual(sid, "original")
            for text in (prompt, other._session()[2]):
                self.assertIn("Договорились встретиться в среду", text)
                self.assertIn("В среду у театра", text)
                for fragment in ("Открой вложение", "example.jpg", "pre.jpg", "old.png", "dummy-test-bytes"):
                    self.assertNotIn(fragment, text)
            # A subsequent refusal must not restore the old rejected message either.
            other.turn_practical_message = other_db.add_message("user", "повторный отказ")["id"]
            await other._discard_filtered_session()
            prompt = other._session()[2]
            self.assertIn("В среду у театра", prompt)
            self.assertNotIn("повторный отказ", prompt)
            self.assertNotIn("Открой вложение", prompt)

    async def test_auto_logs_do_not_displace_dialogue_and_followup_excludes_rejection(self):
        from heather import followup, recall
        with tempfile.TemporaryDirectory() as tmp:
            db = Store(Path(tmp) / "test.db")
            core = make_core(sleeping=False, store=db)
            self.addCleanup(db._db.close)
            db.add_message("user", "Планировали прогулку")
            db.add_message("heather", "Встреча у театра на площади")
            for i in range(150):
                db.add_message("heather", f"Шаг {i}", source="auto")
            tag = "Фиолетовый закрытый тестовый запрос"
            core.turn_practical_message = db.add_message("user", tag)["id"]
            await core._discard_filtered_session()
            core.turn_practical_message = None
            db.add_message("user", "Другой вопрос")
            db.add_message("heather", "Новый ответ")
            restored = core._session()[2]
            self.assertIn("Встреча у театра", restored)
            self.assertNotIn(tag, restored)
            self.assertNotIn(tag, str(followup.Followup(core)._talk(time.time())))
            self.assertNotIn(tag, recall.search(db, "фиолетовый", where="chat"))
            self.assertNotIn(tag, recall.search(db, "другой вопрос", where="chat"))
            self.assertNotIn(tag, str(db.memory_messages(5)))

    def test_recovery_keeps_text_and_discards_image_references(self):
        cleaned = brain.session_activity.text_only(
            "Пример ![снимок](my photo.jpg) [вложение: picture] "
            "https://local.invalid/old.jpg?q=1 data:image/png;base64,abc "
            "/каталог с пробелами/фото.heic [img:tmp/old.png] готов.",
            [{"path": "/каталог с пробелами/фото.heic", "name": "фото.heic"}])
        self.assertEqual(cleaned.split(), ["Пример", "готов."])

    async def test_rejection_preserves_previous_conversation_but_not_queued_messages(self):
        core = make_core(sleeping=False)
        core.store.add_message("user", "обсуждали отпуск")
        core.store.add_message("heather", "обсуждали поездку в Казань")
        core.turn_practical_message = core.store.add_message("user", "неудачное сообщение")["id"]
        core.store.add_message("user", "следующее сообщение в очереди")
        await core._discard_filtered_session()
        self.assertIn("Казань", core._recent_text())
        self.assertNotIn("неудачное сообщение", core._recent_text())
        self.assertNotIn("следующее сообщение", core._recent_text())

    async def test_note_once_and_goes_to_new_session(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        core.store.set("session_started", time.time() - 3600)
        talk(core, n=8, ts=time.time() - 600)
        calls = []

        async def oneshot(prompt, **kw):
            calls.append((prompt, kw))
            return {"text": "Говорили о роботе, остановились на кисти.", "usage": []}

        with mock.patch.object(claude, "oneshot", oneshot):
            await core._ensure_handoff()
            await core._ensure_handoff()                   # второй раз — уже есть
            self.assertEqual(len(calls), 1)
            prompt, kw = calls[0]
            self.assertIn("реплика 7", prompt)
            self.assertEqual(kw["tools"], "")
            self.assertIn("claudeMdExcludes", kw["extra_settings"])
            core._mark_rotate("проверка")
            await core._rotate_if_needed()
        with mock.patch.object(prompts, "persona", lambda: "ХАРАКТЕР"):
            sid, resume, system = core._session()
        self.assertFalse(resume)
        self.assertNotEqual(sid, "s1")
        self.assertIn("Говорили о роботе", system)
        self.assertIn("Записка себе", system)

    async def test_short_talk_gives_no_note(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s1")
        core.store.set("session_started", time.time() - 3600)
        talk(core, n=2)

        async def oneshot(prompt, **kw):
            raise AssertionError("модель звать незачем")
        with mock.patch.object(claude, "oneshot", oneshot):
            await core._ensure_handoff()
        self.assertEqual(core.store.get(brain.HANDOFF_KEY)["text"], "")

    async def test_short_session_carries_previous_note(self):
        core = make_core(sleeping=False)
        core.store.set("session_id", "s2")
        core.store.set("session_started", time.time() - 600)
        core.store.set(brain.HANDOFF_KEY, {"sid": "s1", "ts": time.time() - 3000,
                                           "text": "говорили о кисти робота"})
        talk(core, n=2)
        await core._ensure_handoff()
        h = core.store.get(brain.HANDOFF_KEY)
        self.assertEqual((h["sid"], h["text"]), ("s2", "говорили о кисти робота"))
        self.assertLess(h["ts"], time.time() - 2000)        # возраст записки прежний

    async def test_old_note_is_not_used(self):
        core = make_core(sleeping=False)
        core.store.set(brain.HANDOFF_KEY, {"sid": "x", "ts": time.time() - 3 * 86400,
                                           "text": "старое"})
        with mock.patch.object(prompts, "persona", lambda: "ХАРАКТЕР"):
            _, _, system = core._session()
        self.assertNotIn("старое", system)


class FakeStdin:
    def write(self, _b):
        pass

    async def drain(self):
        pass


class FakeProc:
    returncode = None
    pid = 0
    stdin = FakeStdin()


def chat_with(events, stall=0.15):
    chat = claude.ChatProcess(model="m", system_prompt="", session_id="s", resume=False,
                              stall_sec=stall)
    chat.proc = FakeProc()
    for e in events:
        chat._q.put_nowait(e)
    return chat


def stream(ev, parent=None):
    return {"type": "stream_event", "event": ev, "parent_tool_use_id": parent}


def assistant(blocks, mid="m1", usage=None, parent=None, model="claude-sonnet-5-5"):
    return {"type": "assistant", "parent_tool_use_id": parent,
            "message": {"id": mid, "model": model, "content": blocks, "usage": usage}}


class WatchdogTest(unittest.IsolatedAsyncioTestCase):
    async def collect(self, chat):
        out = []
        async for ev in chat.turn("привет"):
            out.append(ev)
        return out

    async def test_silent_model_is_cut(self):
        chat = chat_with([])
        with mock.patch.object(claude, "_kill_group", lambda p: None):
            with self.assertRaises(claude.ClaudeError) as cm:
                await self.collect(chat)
        self.assertIn("молчит", str(cm.exception))

    async def test_running_tool_waits_longer(self):
        chat = chat_with([
            stream({"type": "message_start"}),
            assistant([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}])])

        async def later():
            await asyncio.sleep(0.4)                       # дольше порога «модель молчит»
            chat._q.put_nowait({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ок"}]}})
            chat._q.put_nowait(stream({"type": "message_start"}))
            chat._q.put_nowait(stream({"type": "content_block_start",
                                       "content_block": {"type": "text"}}))
            chat._q.put_nowait(stream({"type": "content_block_delta",
                                       "delta": {"type": "text_delta", "text": "готово"}}))
            chat._q.put_nowait(stream({"type": "content_block_stop"}))
            chat._q.put_nowait({"type": "result"})
        t = asyncio.create_task(later())
        out = await self.collect(chat)
        await t
        self.assertEqual([e["text"] for e in out if e["kind"] == "text"], ["готово"])

    async def test_after_tool_result_silence_is_cut_again(self):
        chat = chat_with([
            stream({"type": "message_start"}),
            assistant([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]),
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ок"}]}}])
        with mock.patch.object(claude, "_kill_group", lambda p: None):
            with self.assertRaises(claude.ClaudeError):
                await self.collect(chat)

    async def test_usage_once_per_answer_and_subagent_text_hidden(self):
        u = {"input_tokens": 2, "cache_creation_input_tokens": 100,
             "cache_read_input_tokens": 5000, "output_tokens": 30}
        chat = chat_with([
            stream({"type": "message_start"}),
            stream({"type": "content_block_start", "content_block": {"type": "text"}}),
            stream({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "да"}}),
            # текст подзадачи (Agent) в её ответ не идёт
            stream({"type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "ЧУЖОЕ"}}, parent="t9"),
            stream({"type": "content_block_stop"}),
            assistant([{"type": "text", "text": "да"}], usage=u),
            assistant([{"type": "text", "text": "да"}], usage=u),       # тот же ответ, второй блок
            assistant([], mid="sub", usage=u, parent="t9"),
            {"type": "result"}])
        out = await self.collect(chat)
        usage = [e for e in out if e["kind"] == "usage"]
        self.assertEqual([e["main"] for e in usage], [True, False])
        self.assertEqual([e["text"] for e in out if e["kind"] == "text"], ["да"])


class StreamUsageTest(unittest.IsolatedAsyncioTestCase):
    async def test_output_tokens_come_from_the_end_of_answer(self):
        start = {"input_tokens": 2, "cache_read_input_tokens": 40_000, "output_tokens": 1}
        chat = chat_with([
            stream({"type": "message_start", "message": {
                "id": "m1", "model": "claude-sonnet-5-5", "usage": start}}),
            stream({"type": "content_block_start", "content_block": {"type": "text"}}),
            stream({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "да"}}),
            stream({"type": "content_block_stop"}),
            assistant([{"type": "text", "text": "да"}], mid="m1", usage=start),   # ещё пишется
            stream({"type": "message_delta", "usage": {"output_tokens": 345}}),
            stream({"type": "message_stop"}),
            {"type": "result"}])
        out = []
        async for ev in chat.turn("привет"):
            out.append(ev)
        usage = [e for e in out if e["kind"] == "usage"]
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["usage"]["output_tokens"], 345)
        self.assertEqual(claude.context_of(usage[0]["usage"]), 40_002)


class UsageTest(unittest.IsolatedAsyncioTestCase):
    async def test_turn_usage_is_stored(self):
        with tempfile.TemporaryDirectory() as d:
            core = make_core(store=Store(Path(d) / "h.db"), sleeping=False)
            u = {"input_tokens": 3, "cache_creation_input_tokens": 1000,
                 "cache_read_input_tokens": 90_000, "output_tokens": 200}

            class Chat:
                session_id = "s"
                resume = True
                alive = True

                async def turn(self, content):
                    yield {"kind": "usage", "usage": u, "model": "claude-sonnet-5-5", "main": True}
                    yield {"kind": "usage", "usage": u, "model": "claude-sonnet-5-5", "main": False}
                    yield {"kind": "text", "text": "привет", "final": "привет"}
                    yield {"kind": "result", "raw": {}}

            async def ensure():
                return Chat()
            core._ensure_chat = ensure
            await core.run_turn("[..] привет", source="chat")
            rows = core.store.usage_since(0)
            self.assertEqual(len(rows), 1)
            r = rows[0]
            self.assertEqual((r["kind"], r["requests"], r["cr"], r["out"]),
                             ("chat", 2, 180_000, 400))
            self.assertEqual(core.session_ctx, 91_003)
            self.assertEqual(core.store.get("session_ctx"), 91_003)
            core.prefs["session_soft_tokens"] = 150_000
            self.assertIn("разговор", core.usage_text())

    def test_model_usage_from_oneshot(self):
        raw = {"num_turns": 3, "modelUsage": {"claude-haiku-5-5": {
            "inputTokens": 2, "outputTokens": 40, "cacheReadInputTokens": 500,
            "cacheCreationInputTokens": 600}}}
        self.assertEqual(claude.model_usage(raw), [{"model": "claude-haiku-5-5", "requests": 3,
                                                    "inp": 2, "cw": 600, "cr": 500, "out": 40}])
        self.assertEqual(claude.model_usage({}), [])


class ResumeTest(unittest.IsolatedAsyncioTestCase):
    async def test_wake_restarts_idle_chat(self):
        core = make_core(sleeping=False, deep_idle=False)
        stopped = []

        class Chat:
            alive = True

            async def stop(self):
                stopped.append(1)
        core.chat = Chat()
        core.last_activity = time.time()
        core.add_event = lambda *a, **k: None
        core.on_system_sleep(False)
        await asyncio.sleep(0.05)
        self.assertEqual(stopped, [1])
        self.assertIsNone(core.chat)
        self.assertGreater(core.resumed_at, time.time() - 5)


if __name__ == "__main__":
    unittest.main()
