"""Ядро и телефон: кто слушает (последнее «включить»), разговор с телефона переживает
блокировку компьютера и обрыв связи, но не перезапуск приложения; звук телефона — только
в свои уши и не на её голос; что телефону можно, а что только за компьютером."""

import asyncio
import threading
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heather import config
from tests.test_listen_core import Base


class FakeClient:
    def __init__(self, dev_id, fresh=False):
        self.dev_id = dev_id
        self.fresh = fresh
        self.sent = []
        self.alive = True

    def send(self, obj):
        self.sent.append(obj)

    def types(self):
        return [m.get("type") for m in self.sent]


class FakePhone:
    def __init__(self):
        self.clients = {}
        self.to_device = []
        self.broadcasts = []
        self.internet = False
        self.files = []

    def device_client(self, dev):
        return self.clients.get(dev)

    def send_device(self, dev, obj):
        self.to_device.append((dev, obj))

    def broadcast(self, obj):
        self.broadcasts.append(obj)

    def player(self, dev):
        return ("player", dev)

    def status(self):
        return {"internet": self.internet, "paired": 1, "online": len(self.clients),
                "tunnel": False, "paths": []}

    def set_internet(self, on):
        self.internet = on

    async def send_file(self, c, rid, path, meta):
        self.files.append((rid, path))


class PhoneBase(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.phone = FakePhone()
        self.core.phone = self.phone
        self.ph = FakeClient("dev1")
        self.phone.clients["dev1"] = self.ph
        self.core.voice.remote_player = None

    def talk_msgs(self):
        return [o for d, o in self.phone.to_device if o.get("type") == "talk"]


class SourceTest(PhoneBase):
    async def test_late_pc_probe_does_not_take_over_phone(self):
        entered, resume = threading.Event(), threading.Event()

        def probe():
            entered.set()
            resume.wait(3)
            return False
        self.core.ui.locked_hint = probe
        pending = asyncio.create_task(self.core.set_mode("voice"))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            await self.core.set_mode("walk", self.ph.dev_id)
        finally:
            resume.set()
            await pending
        self.assertEqual(self.core.voice_src, self.ph.dev_id)
        self.assertEqual(self.core.listener.source, "phone")
        await self.core.set_mode("voice", self.ph.dev_id)
        self.assertTrue(self.talk_msgs()[-2]["switching"])
        self.assertTrue(self.talk_msgs()[-1]["on"])

    async def test_phone_talk_uses_phone_source_and_headphones(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "walk"})
        lis = self.core.listener
        self.assertEqual(lis.source, "phone")
        self.assertEqual(self.core.voice_src, "dev1")
        self.assertEqual(self.core.mode, "walk")
        self.assertEqual(self.core.voice.remote_player(), ("player", "dev1"))
        self.assertEqual(self.talk_msgs()[-1], {"type": "talk", "on": True, "walk": True})

    async def test_last_pressed_wins_one_line(self):
        await self.core.set_mode("voice")                       # компьютер
        pc = self.core.listener
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "voice"})
        self.assertIn("stop", pc.calls)
        self.assertEqual(self.core.listener.source, "phone")
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("с телефона", self.notes()[0])
        await self.core.set_mode("voice")                       # и обратно
        self.assertEqual(self.core.listener.source, "mic")
        self.assertIsNone(self.core.voice.remote_player)
        self.assertEqual(self.talk_msgs()[-1], {"type": "talk", "on": False})
        self.assertEqual(len(self.notes()), 2)

    async def test_walk_not_from_pc(self):
        await self.core.set_mode("walk")
        self.assertEqual(self.core.mode, "both")
        self.assertIsNone(self.core.listener)
        self.assertIn("с телефона", self.notes()[0])

    async def test_pc_lock_does_not_stop_phone_talk(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "walk"})
        self.core.on_lock(True)
        await self.settle()
        self.assertEqual(self.core.mode, "walk")
        self.assertTrue(self.core.listener.running)

    async def test_pc_lock_still_stops_pc_talk(self):
        await self.core.set_mode("voice")
        self.core.on_lock(True)
        await self.settle()
        self.assertEqual(self.core.mode, "both")

    async def test_phone_offline_cannot_start(self):
        self.phone.clients.clear()
        await self.core.set_mode("voice", src="dev1")
        self.assertEqual(self.core.mode, "both")
        self.assertIn("телефон не на связи", self.notes()[0])


class LinkTest(PhoneBase):
    async def test_drop_and_return_keeps_talking(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "voice"})
        del self.phone.clients["dev1"]
        self.core._phone_gone(self.ph)
        self.assertEqual(self.core.listen_state, "nolink")
        self.assertEqual(self.core.mode, "voice")               # разговор не выключен
        back = FakeClient("dev1")
        self.phone.clients["dev1"] = back
        self.core._phone_hello(back)
        self.assertEqual(back.sent[0], {"type": "talk", "on": True, "walk": False})
        self.core._phone_audio(self.ph, b"x" * 64)
        self.assertEqual(self.core.listener.fed, [])
        self.core._phone_audio(back, b"a" * 64)
        self.assertEqual(self.core.listener.fed, [b"a" * 64])
        self.assertEqual(self.core.listen_state, "listening")

    async def test_app_restart_turns_talk_off(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "voice"})
        self.core._phone_hello(FakeClient("dev1", fresh=True))
        await self.settle()
        self.assertEqual(self.core.mode, "both")
        self.assertIsNone(self.core.listener)
        self.assertIn("перезапущено", self.notes()[-1])

    async def test_audio_only_from_source_and_not_while_she_speaks(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "voice"})
        lis = self.core.listener
        self.core._phone_audio(FakeClient("other"), b"x" * 64)
        self.assertEqual(lis.fed, [])
        self.core._phone_audio(self.ph, b"a" * 64)
        self.assertEqual(lis.fed, [b"a" * 64])
        self.core._audio_start()                                # её голос в наушниках
        self.core._phone_audio(self.ph, b"b" * 64)
        self.assertEqual(lis.fed, [b"a" * 64])
        self.core._audio_end(False)
        self.core._phone_audio(self.ph, b"c" * 64)
        self.assertEqual(lis.fed[-1], b"c" * 64)

    async def test_transcript_marked_phone(self):
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "walk"})
        self.core._on_listen_event(self.core.listener, {"type": "transcript", "text": "привет"})
        await self.settle()
        self.assertIn("голосом, с телефона", self.turns[-1]["content"])


class CommandsTest(PhoneBase):
    async def test_phone_text_stops_pc_mic_and_replies_on_phone(self):
        await self.core.set_mode("voice")
        mic = self.core.listener
        await self.core._phone_cmd(self.ph, {"cmd":"send", "text":"с телефона", "draft":"hello"})
        self.assertFalse(mic.running)
        self.assertIsNone(self.core.listener)
        self.assertIsNone(self.core.voice_src)
        self.assertEqual(self.core.mode, "both")
        self.assertEqual(self.core._phone_voice()(), ("player", "dev1"))
        self.assertTrue(self.core.on_phone)

    async def test_draft_is_accepted_once_per_device_across_restart(self):
        from heather.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.db"
            cmd = {"cmd":"send", "text":"встреча", "draft":"d"}
            for _ in range(2):
                self.core.store = db = Store(path)
                try:
                    await self.core._phone_cmd(self.ph, cmd)
                finally:
                    db._db.close()
            self.assertEqual(len(self.turns), 1)
            self.assertEqual([msg["ok"] for msg in self.ph.sent if msg.get("draft") == "d"], [True, True])
            self.core.store = db = Store(path)
            try:
                await self.core._phone_cmd(self.ph, {**cmd, "text":"изменено"})
                self.assertFalse(self.ph.sent[-1]["ok"])
                self.assertEqual(len(self.turns), 1)
                await self.core._phone_cmd(FakeClient("other"), cmd)
                self.assertEqual(len(self.turns), 2)
                db.delete_range(0, 1e12)
                self.assertEqual(db._db.execute("SELECT count(*) FROM phone_receipts").fetchone()[0], 0)
            finally:
                db._db.close()

    async def test_clear_draft_only_after_storage(self):
        receipts = []
        self.ph.send = lambda packet: receipts.append((packet, len(self.core.store.msgs)))
        for text in ("", "x" * 20001, "привет"):
            await self.core._phone_cmd(self.ph, {"cmd": "send", "text": text, "draft": "draft-1"})
        self.assertEqual([(p["ok"], n) for p, n in receipts if p.get("draft") == "draft-1"],
                         [(False, 0), (False, 0), (True, 1)])

    async def test_cards_and_desktop_actions_refused(self):
        decided = []
        self.core.decide_card = lambda cid, allow: decided.append((cid, allow))
        for cmd in ({"cmd": "card", "id": "c1", "allow": True},
                    {"cmd": "fan_action", "module": "x", "action": "y"},
                    {"cmd": "open_file", "path": "/etc/passwd"},
                    {"cmd": "attach_uris", "token": "t", "uris": ["file:///etc/passwd"]},
                    {"cmd": "attach_screenshot", "token": "t"}):
            await self.core._phone_cmd(self.ph, cmd)
        self.assertEqual(decided, [])
        self.assertEqual(self.ph.sent, [])

    async def test_text_from_phone_marked(self):
        await self.core._phone_cmd(self.ph, {"cmd": "send", "text": "купи хлеба"})
        self.assertIn("с телефона", self.turns[-1]["content"])
        self.assertNotIn("голосом", self.turns[-1]["content"])

    async def test_attachments_only_from_media(self):
        with tempfile.TemporaryDirectory() as t:
            media_dir = Path(t) / "media"
            media_dir.mkdir()
            good = media_dir / "фото.jpg"
            good.write_bytes(b"\xff\xd8jpg")
            outside = Path(t) / "secret.txt"
            outside.write_text("нет")
            link = media_dir / "link.txt"
            link.symlink_to(outside)
            with mock.patch.object(config, "MEDIA", media_dir):
                await self.core._phone_cmd(self.ph, {"cmd": "send", "text": "смотри", "attachments": [
                    {"path": str(good), "name": "фото.jpg"},
                    {"path": str(outside), "name": "secret.txt"},
                    {"path": str(link), "name": "link.txt"},
                    {"path": str(media_dir / "../secret.txt"), "name": "x"}]})
                msg = self.core.store.msgs[-1]
                self.assertEqual([a["name"] for a in msg["attachments"]], ["фото.jpg"])
                await self.core._phone_cmd(self.ph, {"cmd": "fetch", "rid": 1, "path": str(outside)})
                await self.core._phone_cmd(self.ph, {"cmd": "fetch", "rid": 2, "path": str(link)})
                await self.core._phone_cmd(self.ph, {"cmd": "fetch", "rid": 3, "path": str(good)})
        self.assertEqual([m["rid"] for m in self.ph.sent if m["type"] == "file_error"], [1, 2])
        self.assertEqual([rid for rid, _p in self.phone.files], [3])

    async def test_hush_from_phone_and_send_now_only_own_talk(self):
        await self.core.set_mode("voice")                       # разговор у компьютера
        await self.core._phone_cmd(self.ph, {"cmd": "send_now"})
        self.assertNotIn("send_now", self.core.listener.calls)
        await self.core._phone_cmd(self.ph, {"cmd": "set_mode", "mode": "voice"})
        await self.core._phone_cmd(self.ph, {"cmd": "send_now"})
        self.assertIn("send_now", self.core.listener.calls)

    async def test_ready_sends_init_and_net_switch(self):
        self.core.session_ctx = 77202
        with mock.patch.object(config, "SELF", Path("/nonexistent")):
            await self.core._phone_cmd(self.ph, {"cmd": "ready"})
        types = self.ph.types()
        self.assertEqual(types[0], "init")
        self.assertEqual(self.ph.sent[0]["session_tokens"], 77202)
        self.assertIn("phone_state", types)
        await self.core._phone_cmd(self.ph, {"cmd": "phone_net", "value": "everywhere"})
        self.assertTrue(self.phone.internet)
        self.assertEqual(self.phone.broadcasts[-1]["net"], "everywhere")

    async def test_session_count_reaches_phone_during_chat_and_after_reset(self):
        with mock.patch.object(self.core.store, "usage_since", create=True, return_value=[]):
            self.core.session_ctx = 26508
            self.core._push_usage()
            self.assertEqual(self.phone.broadcasts[-1]["type"], "usage")
            self.assertEqual(self.phone.broadcasts[-1]["session_tokens"], 26508)
            self.core.session_ctx = 0
            self.core._push_usage()
            self.assertEqual(self.phone.broadcasts[-1]["session_tokens"], 0)

    async def test_push_reaches_phones(self):
        self.core._push({"type": "status", "text": "думает…", "busy": True})
        self.assertEqual(self.phone.broadcasts[-1]["type"], "status")


if __name__ == "__main__":
    unittest.main()
