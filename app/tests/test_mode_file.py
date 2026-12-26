"""state/mode.json: режим чата для модулей (музыка встаёт на паузу в голосовом разговоре)."""

import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heather import brain, modefile
from tests.fakecore import make_core


class ModeFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "mode.json"

    def tearDown(self):
        self.tmp.cleanup()

    def read(self):
        return json.loads(self.path.read_text())

    def test_format_and_mode(self):
        self.assertTrue(modefile.write(self.path, "both", None, now=1794830000.5))
        self.assertEqual(self.read(), {"mode": "both", "updated_at": 1794830000.5, "voice_src": None})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_voice_src_kinds(self):
        modefile.write(self.path, "voice", "pc")
        self.assertEqual(self.read()["voice_src"], "pc")
        modefile.write(self.path, "walk", "a1b2c3-phone-id")
        self.assertEqual(self.read()["voice_src"], "phone")      # id телефона наружу не уходит
        self.assertNotIn("a1b2c3", self.path.read_text())

    def test_atomic_replace_leaves_no_temp_and_keeps_old_on_failure(self):
        modefile.write(self.path, "text", None)
        with mock.patch.object(modefile.os, "replace", side_effect=OSError("диск")):
            self.assertFalse(modefile.write(self.path, "voice", "pc"))
        self.assertEqual(self.read()["mode"], "text")            # прежний файл цел
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["mode.json"])

    def test_write_error_does_not_raise(self):
        bad = Path(self.tmp.name) / "file"
        bad.write_text("")
        self.assertFalse(modefile.write(bad / "mode.json", "text", None))   # родитель — файл

    def test_existing_file_with_other_mode_gets_0600(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{}")
        os.chmod(self.path, 0o644)
        modefile.write(self.path, "text", None)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


class CoreModeFileTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mode.json"
        self.core = make_core(mode_path=self.path)
        self.core.add_event = lambda *a, **k: None
        self.core._note = lambda *a, **k: None

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def read(self):
        return json.loads(self.path.read_text())

    async def test_set_mode_writes_file(self):
        for mode in ("both", "silence", "text"):
            await self.core.set_mode(mode)
            d = self.read()
            self.assertEqual(d["mode"], mode)
            self.assertIsNone(d["voice_src"])

    async def test_talk_modes_carry_source_and_leaving_clears_it(self):
        async def fake_listen_on(src):
            self.core.voice_src = src
            self.core._mode_file()

        self.core._listen_on = fake_listen_on
        await self.core.set_mode("voice")
        self.assertEqual((self.read()["mode"], self.read()["voice_src"]), ("voice", "pc"))
        await self.core.set_mode("walk", src="phone-123")
        self.assertEqual((self.read()["mode"], self.read()["voice_src"]), ("walk", "phone"))
        await self.core.set_mode("both")             # настоящий _listen_off
        self.assertEqual((self.read()["mode"], self.read()["voice_src"]), ("both", None))

    async def test_mode_change_refreshes_world_block(self):
        calls = []

        async def refresh():
            calls.append(self.core.mode)

        spawned = []
        self.core.refresh_world = refresh
        self.core.spawn = lambda coro: spawned.append(coro)
        await self.core.set_mode("silence")
        for c in spawned:
            await c
        self.assertEqual(calls, ["silence"])
        test_core = make_core()                       # у тестовых ядер world.md не трогается
        test_core.add_event = lambda *a, **k: None
        test_core.spawn = lambda coro: self.fail("тестовое ядро не должно трогать world.md")
        await test_core.set_mode("both")

    async def test_keys_are_the_brain_modes(self):
        self.assertEqual(set(brain.MODE_RU), {"text", "voice", "both", "walk", "silence"})
        self.assertEqual(set(brain.TALK), {"voice", "walk"})

    async def test_minute_loop_refreshes_updated_at(self):
        await self.core.set_mode("both")
        first = self.read()["updated_at"]
        with mock.patch.object(modefile, "INTERVAL", 0.01):
            task = asyncio.create_task(self.core._mode_file_loop())
            await asyncio.sleep(0.05)
            self.core.stopping = True
            await asyncio.wait_for(task, 1)
        self.assertGreater(self.read()["updated_at"], first)

    async def test_test_cores_never_touch_the_live_file(self):
        core = make_core()
        self.assertFalse(hasattr(core, "mode_path"))
        core._mode_file()                             # без пути — ничего не пишет и не падает


if __name__ == "__main__":
    unittest.main()
