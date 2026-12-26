"""Голосовой разговор в ядре: режим, откаты, транскрипт → сообщение, глушение эха,
«получила», хоткеи. Уши подставные — без процессов, микрофона и видеокарты."""

import asyncio
import unittest
from unittest import mock

from heather import brain
from heather import listen_logic as L
from heather.listen import ListenError
from tests.fakecore import make_core


class FakeListener:
    instances = []
    fail_with = None          # ListenError — start() откажет
    start_delay = 0.0

    def __init__(self, on_event, source="mic"):
        self.on_event = on_event
        self.source = source
        self.fed = []
        self.cfg = dict(L.DEFAULTS)
        self.running = False
        self.muted = False
        self.speaking = False
        self.held = False
        self.idle_event = asyncio.Event()
        self.idle_event.set()
        self.calls = []
        FakeListener.instances.append(self)

    async def start(self):
        self.calls.append("start")
        if FakeListener.start_delay:
            await asyncio.sleep(FakeListener.start_delay)
        if FakeListener.fail_with:
            raise FakeListener.fail_with
        if "stop" in self.calls:
            raise ListenError("crash", "остановлено")
        self.running = True
        self.on_event({"type": "mic", "open": True})

    async def stop(self):
        self.calls.append("stop")
        self.running = False

    def kill_now(self):
        self.calls.append("kill_now")
        self.running = False

    def feed(self, pcm):
        self.fed.append(pcm)
        return True

    def mute(self):
        self.calls.append("mute")
        self.muted = True

    def unmute(self, tail_ms=None):
        self.calls.append(("unmute", tail_ms))
        self.muted = False

    def hold(self, on=None):
        self.calls.append(("hold", on))

    def send_now(self):
        self.calls.append("send_now")


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeListener.instances = []
        FakeListener.fail_with = None
        FakeListener.start_delay = 0.0
        self.p = mock.patch.object(brain, "Listener", FakeListener)
        self.p.start()
        self.core = make_core(mode="both")
        self.core.spawn = lambda coro: asyncio.get_running_loop().create_task(coro)
        self.core.ui.set_tray = lambda **kw: self.tray.append(kw)
        self.tray = []
        self.turns = []

        async def run_turn(content, source, deep=False, msg_id=None):
            self.turns.append({"content": content, "source": source, "msg_id": msg_id})
            return ""
        self.core.run_turn = run_turn

    async def asyncTearDown(self):
        self.p.stop()

    def notes(self):
        return [m["text"] for m in self.core.store.msgs if m["role"] == "note"]

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)
