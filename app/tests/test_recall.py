"""Инструмент recall: поиск по переписке, дневнику и холодной памяти."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from heather import config, recall
from heather.store import Store
from tests.fakecore import make_core


class RecallTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / "diary").mkdir()
        (t / "memory" / "cold").mkdir(parents=True)
        self.patches = [mock.patch.object(config, "HOME", t),
                        mock.patch.object(config, "DIARY", t / "diary"),
                        mock.patch.object(config, "MEMORY", t / "memory")]
        for p in self.patches:
            p.start()
        self.store = Store(t / "h.db")
        now = time.time()
        self.store.add_message("user", "Подготовил подпись к стенду музея",
                               ts=now - 5 * 86400)
        self.store.add_message("heather", "[warmly] Здорово, экспозиция готова!",
                               ts=now - 5 * 86400 + 20)
        self.store.add_message("user", "Зима длилась долго", ts=now - 86400)
        self.store.add_message("note", "служебная записка про стенд", ts=now - 80000)
        (t / "diary" / "2026-11-15.md").write_text(
            "# 15.11\n\n**Что было** — он правильно добавил макет к стенду.\n\n"
            "**Что я чувствую** — спокойно.\n", "utf-8")
        (t / "memory" / "cold" / "about-him-details.md").write_text(
            "- [ты сказал] На полке Atlas есть макет SkyCity.\n", "utf-8")

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_stems(self):
        self.assertEqual(recall.stems("Что он говорил про стенда музея?"), ["стен", "музе"])
        self.assertEqual(recall.stems("как это"), [])

    def test_finds_chat_with_reply_and_diary(self):
        out = recall.search(self.store, "стенд музея")
        self.assertIn("подпись к стенду", out)
        self.assertIn("→ Я: «Здорово", out)                 # ответ рядом, без тега голоса
        self.assertNotIn("[warmly]", out)
        self.assertNotIn("служебная записка", out)
        self.assertIn("diary/2026-11-15.md", out)
        self.assertIn("добавил макет", out)

    def test_word_forms_and_scopes(self):
        self.assertIn("длилась долго", recall.search(self.store, "Зиму", where="chat"))
        self.assertIn("SkyCity", recall.search(self.store, "atlas skycity", where="memory"))
        self.assertNotIn("Переписка", recall.search(self.store, "стенд", where="diary"))

    def test_nothing_found_is_said_plainly(self):
        out = recall.search(self.store, "Калининград янтарь")
        self.assertIn("ничего не нашлось", out)
        self.assertIn("спроси", out)
        self.assertIn("слишком общий", recall.search(self.store, "что это"))

    def test_forgotten_messages_leave_the_index(self):
        self.store.delete_range(time.time() - 6 * 86400, time.time() - 4 * 86400)
        self.assertNotIn("Переписка", recall.search(self.store, "стенд музея", where="chat"))

    def test_index_is_built_for_existing_database(self):
        import sqlite3
        p = Path(self.tmp.name) / "old.db"
        db = sqlite3.connect(p)
        db.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,"
                         " role TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', attachments TEXT NOT NULL"
                         " DEFAULT '[]', source TEXT NOT NULL DEFAULT 'chat', reaction INTEGER NOT NULL"
                         " DEFAULT 0, unread INTEGER NOT NULL DEFAULT 0);"
                         "INSERT INTO messages(ts, role, text) VALUES (1, 'user', 'про старый принтер');")
        db.commit()
        db.close()
        self.assertEqual(len(Store(p).search_messages(["принтер"])), 1)

    async def test_tool_through_core(self):
        core = make_core(store=self.store)
        r = await core.tool("chat", "recall", {"query": "стенд музея", "limit": 3})
        self.assertTrue(r["ok"])
        self.assertIn("стенду", r["result"])
        r = await core.tool("inner", "recall", {"query": "стенд"})
        self.assertFalse(r["ok"])                           # только в разговоре


if __name__ == "__main__":
    unittest.main()


class SamplesTest(unittest.TestCase):
    def test_file_from_reactions(self):
        from heather import samples
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "h.db")
            a = store.add_message("heather", "[softly] Ты закончил стенд — музей откроет "
                                             "выставку завтра.", source="initiative")
            b = store.add_message("heather", "Зал пока закрыт.")
            store.add_message("heather", "Без реакции — не образец.")
            store.set_reaction(a["id"], 1)
            store.set_reaction(b["id"], -1)
            path = Path(d) / "samples.md"
            with mock.patch.object(config, "DEV", False):
                self.assertTrue(samples.rebuild(store, path))
                self.assertFalse(samples.rebuild(store, path))      # не изменилось — не трогаем
            text = path.read_text("utf-8")
            self.assertIn("## Зашло 👍", text)
            self.assertIn("(написала первой): «Ты закончил стенд", text)
            self.assertNotIn("[softly]", text)
            self.assertIn("## Не зашло 👎", text)
            self.assertNotIn("Без реакции", text)
            store.set_reaction(a["id"], 0)
            store.set_reaction(b["id"], 0)
            with mock.patch.object(config, "DEV", False):
                samples.rebuild(store, path)
            self.assertIn("Пока пусто", path.read_text("utf-8"))
