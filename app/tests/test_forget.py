"""«Забыть период» вместо удаления базы, отметка рождения вне базы, копии базы.

14.11 и 19.11 хозяин удалял heather.db, чтобы убрать разговор: вместе с ним пропадали вся
переписка, реакции, отметка рождения (и «самый первый запуск» разыгрывался заново), а
дословные журналы сессий Claude Code при этом оставались на диске.
"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from heather import brain, config
from heather.store import Store
from tests.fakecore import make_core


def log_file(folder: Path, sid: str, first_ts: float, chat: bool = True) -> Path:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(first_ts))
    text = ("[четверг, 19 ноября 2026, 00:14 · режим: только текст]\\nпривет" if chat
            else "Напиши модуль «x».")
    f = folder / f"{sid}.jsonl"
    f.write_text(json.dumps({"type": "user", "timestamp": stamp,
                             "message": {"role": "user", "content": [
                                 {"type": "text", "text": text}]}},
                            ensure_ascii=False, separators=(",", ":")).replace("\\\\n", "\\n")
                 + "\n", "utf-8")
    (folder / sid).mkdir()
    (folder / sid / "sub.jsonl").write_text("{}", "utf-8")
    return f


class ForgetTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.logs = t / "logs"
        self.media = t / "media"
        self.memory = t / "memory"
        for d in (self.logs, self.media, self.memory, t / "diary"):
            d.mkdir()
        self.patches = [mock.patch("heather.history.session_logs_dir", lambda: self.logs),
                        mock.patch.object(config, "MEDIA", self.media),
                        mock.patch.object(config, "MEMORY", self.memory),
                        mock.patch.object(config, "DIARY", t / "diary"),
                        mock.patch.object(config, "HOME", t)]
        for p in self.patches:
            p.start()
        self.core = make_core(store=Store(t / "h.db"), sleeping=False,
                              loop=asyncio.get_running_loop())
        self.core.inits = 0
        self.core._send_init = lambda: setattr(self.core, "inits", self.core.inits + 1)
        self.core.backups = []
        self.core._backup_db = lambda fresh=False: self.core.backups.append(fresh)
        self.now = time.time()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def fill(self):
        s, now = self.core.store, self.now
        pic = self.media / "evening.png"
        pic.write_bytes(b"x")
        keep = self.media / "morning.png"
        keep.write_bytes(b"x")
        s.add_message("user", "утро", [{"path": str(keep), "name": "m"}], ts=now - 9 * 3600)
        s.add_message("heather", "доброе утро", ts=now - 9 * 3600 + 5)
        s.add_message("user", "тяжёлый разговор", ts=now - 3600)
        s.add_message("heather", "ответ", [{"path": str(pic), "name": "e"}], ts=now - 3500)
        s.add_message("user", "после", ts=now - 60)
        s.add_event("focus", {"title": "вечер"}, ts=now - 3550)
        s.add_event("focus", {"title": "утро"}, ts=now - 9 * 3600)
        s.set("born", 111.0)
        s.set("session_id", "cur")
        s.set(brain.WAKES_KEY, [{"ts": now - 3400, "kind": "pulse", "reason": "вечер"},
                                {"ts": now - 8 * 3600, "kind": "pulse", "reason": "утро"}])
        s.set(brain.HANDOFF_KEY, {"sid": "old", "ts": now - 3000, "text": "про вечер"})
        s.add_usage("chat", "m", 1, 1, 1, 1, 1, ts=now - 3500)
        return pic, keep

    async def test_dry_run_counts_and_changes_nothing(self):
        self.fill()
        r = await self.core.forget(self.now - 2 * 3600, self.now - 1800, dry=True)
        self.assertEqual(r["count"], 2)
        self.assertEqual(len(self.core.store.messages(limit=50)), 5)

    async def test_forget_removes_period_and_keeps_the_rest(self):
        pic, keep = self.fill()
        cur = log_file(self.logs, "cur", self.now - 5 * 3600)
        evening = log_file(self.logs, "evening", self.now - 4000)        # другая сессия вечера
        old = log_file(self.logs, "old", self.now - 30 * 3600)
        os.utime(old, (self.now - 20 * 3600,) * 2)                       # кончилась до периода
        shop = log_file(self.logs, "shop", self.now - 3700, chat=False)  # посторонняя сессия в то же время
        note = self.memory / "lessons.md"
        note.write_text("урок", "utf-8")
        os.utime(note, (self.now - 3000,) * 2)

        r = await self.core.forget(self.now - 2 * 3600, self.now - 1800)
        self.assertTrue(r["ok"], r)
        s = self.core.store
        self.assertEqual([m["text"] for m in s.messages(limit=50)], ["утро", "доброе утро", "после"])
        self.assertEqual([e["data"]["title"] for e in s.events_since(0)], ["утро"])
        self.assertEqual([w["reason"] for w in s.get(brain.WAKES_KEY)], ["утро"])
        self.assertIsNone(s.get(brain.HANDOFF_KEY))
        self.assertIsNone(s.get("session_id"))                  # дальше — новая сессия
        self.assertEqual(s.get("born"), 111.0)                  # рождение на месте
        self.assertEqual(len(s.usage_since(0)), 1)              # расход (без слов) остался
        self.assertFalse(pic.exists())
        self.assertTrue(keep.exists())
        self.assertFalse(cur.exists() or (self.logs / "cur").exists())
        self.assertFalse(evening.exists())
        self.assertTrue(old.exists() and shop.exists())
        self.assertEqual(self.core.inits, 1)                    # окно перерисовано
        self.assertEqual(self.core.backups, [True])             # старые копии базы выброшены
        self.assertIn("memory/lessons.md", r["result"])
        # стёртого нет и в самом файле базы
        raw = b"".join(p.read_bytes() for p in Path(self.tmp.name).glob("h.db*"))
        self.assertNotIn("тяжёлый разговор".encode(), raw)

    async def test_old_period_keeps_todays_session(self):
        self.fill()
        self.core.store.set("session_started", self.now - 600)       # сессия моложе периода
        cur = log_file(self.logs, "cur", self.now - 600)
        evening = log_file(self.logs, "evening", self.now - 4000)
        r = await self.core.forget(self.now - 2 * 3600, self.now - 1800)
        self.assertTrue(r["ok"])
        self.assertEqual(self.core.store.get("session_id"), "cur")
        self.assertTrue(cur.exists())
        self.assertFalse(evening.exists())
        self.assertIn("продолжается", r["result"])

    async def test_shared_media_index_and_identical_later_task(self):
        core, now = self.core, self.now
        pic, _ = self.fill()
        old = core.store.add_message("user", "редкоесловотест", ts=now - 3550)
        latest = core.store.add_message("user", "редкоесловотест", [{"path": str(pic)}], ts=now)
        core.autorun.on = True
        self.assertTrue(core.store.work.enqueue(latest["id"]))
        self.assertTrue(core.autorun.jobs.take_next())
        await core.forget(now - 7200, now - 1800, logs=False)
        self.assertIsNone(core.store.message(old["id"]))
        self.assertTrue(pic.is_file())
        self.assertTrue(core.autorun.on)
        if core.store.fts:
            ids = core.store._db.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'редкоесловотест'")
            self.assertEqual([r[0] for r in ids], [latest["id"]])
        await core.forget(now - 1, now + 1, logs=False)
        self.assertFalse(core.autorun.on)
        self.assertFalse(core.autorun.task)
        self.assertFalse(pic.exists())

    async def test_forget_removes_recovery_context(self):
        core = self.core
        core.store.add_message("user", "Старая секретная тема", ts=self.now - 80)
        core.store.add_message("heather", "Секретная деталь", ts=self.now - 70)
        core.turn_practical_message = core.store.add_message("user", "Отклонено", ts=self.now - 60)["id"]
        await core._discard_filtered_session()
        core.turn_practical_message = None
        self.assertIn("Секретная деталь", core._recent_text())
        await core.forget(self.now - 100, self.now - 65, logs=False)
        self.assertNotIn("Секретная деталь", core._session()[2])
        self.assertFalse(core.store.get(brain.RECOVERY_IDS_KEY))
        self.assertTrue(core.store.get(brain.REJECTED_IDS_KEY))
        await core.forget(self.now - 65, self.now - 50, logs=False)
        self.assertFalse(core.store.get(brain.REJECTED_IDS_KEY))

    async def test_keep_logs(self):
        self.fill()
        cur = log_file(self.logs, "cur", self.now - 5 * 3600)
        r = await self.core.forget(self.now - 2 * 3600, self.now - 1800, logs=False)
        self.assertTrue(r["ok"])
        self.assertTrue(cur.exists())
        self.assertIn("оставлены", r["result"])

    async def test_refuses_while_she_answers(self):
        self.fill()
        async with self.core.turn_lock:
            r = await self.core.forget(self.now - 2 * 3600, self.now)
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.core.store.messages(limit=50)), 5)

    async def test_bad_period(self):
        self.assertFalse((await self.core.forget(self.now, self.now - 5))["ok"])


class BornTest(unittest.IsolatedAsyncioTestCase):
    async def test_wiped_database_is_not_a_new_birth(self):
        with tempfile.TemporaryDirectory() as d:
            born_file = Path(d) / "born.json"
            born_file.write_text(json.dumps({"born": 12345.0}), "utf-8")
            core = make_core(store=Store(Path(d) / "new.db"), sleeping=False,
                             loop=asyncio.get_running_loop())
            core.births = 0

            async def birth():
                core.births += 1
            core._birth = birth
            core.refresh_world = birth
            core.loop = mock.Mock()                          # call_later для world.md
            core.maybe_sleep = lambda why: birth()
            core.spawn = lambda coro: coro.close()

            async def fast_sleep(_s):
                raise asyncio.CancelledError()               # дальше старта не идём
            with mock.patch.object(brain, "BORN_FILE", born_file), \
                    mock.patch.object(config, "DEV", False), \
                    mock.patch.object(brain.asyncio, "sleep", fast_sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await core._after_start()
            self.assertEqual(core.births, 0)

    def test_read_write(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "born.json"
            with mock.patch.object(brain, "BORN_FILE", f):
                self.assertEqual(brain._read_born(), 0.0)
                brain._write_born(77.5)
                self.assertEqual(brain._read_born(), 77.5)


class BackupTest(unittest.TestCase):
    def test_backup_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            store = Store(state / "h.db")
            store.add_message("user", "привет")
            core = make_core(store=store)
            (state / "backups").mkdir()
            for i in range(1, 10):
                (state / "backups" / f"heather-2026110{i}.db").write_text("x")
            with mock.patch.object(config, "STATE", state), mock.patch.object(config, "DEV", False):
                core._backup_db()
                names = sorted(p.name for p in (state / "backups").glob("*.db"))
                self.assertEqual(len(names), brain.BACKUPS_KEEP)
                today = state / "backups" / f"heather-{time.strftime('%Y%m%d')}.db"
                self.assertEqual(Store(today).messages()[0]["text"], "привет")
                core._backup_db(fresh=True)
                self.assertEqual([p.name for p in (state / "backups").glob("*.db")], [today.name])


if __name__ == "__main__":
    unittest.main()
