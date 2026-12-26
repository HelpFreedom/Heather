"""Лёгкое ядро для тестов: настоящий класс Core без процессов claude, окна и диска."""

import asyncio
import tempfile
import time
from datetime import datetime
from pathlib import Path

from heather import config
from heather.autorun import Autorun
from heather.brain import Core
from heather.followup import Followup


class FakeUI:
    def __init__(self):
        self.pushed = []

    def push(self, obj):
        self.pushed.append(obj)

    def set_tray(self, **_kw):
        pass


class FakeStore:
    def __init__(self):
        self.msgs = []
        self.kv = {}
        self.events = []

    # kv
    def get(self, k, default=None):
        return self.kv.get(k, default)

    def set(self, k, v):
        self.kv[k] = v

    def set_many(self, values):
        self.kv.update(values)

    # сообщения
    def add_message(self, role, text, attachments=None, source="chat", unread=False, ts=None, receipt=None, quote=None):
        if receipt:
            if not hasattr(self, "receipts"):
                self.receipts = {}
            if receipt in self.receipts:
                return {"receipt_only": self.receipts[receipt] == (text, attachments)}
            self.receipts[receipt] = (text, attachments)
        m = {"id": len(self.msgs) + 1, "ts": ts or time.time(), "role": role, "text": text,
             "attachments": attachments or [], "source": source, "unread": unread, "reaction": 0}
        self.msgs.append(m)
        return m

    def messages(self, before_id=None, limit=50, *, dialogue=False):
        ms = [m for m in self.msgs if before_id is None or m["id"] < before_id]
        if dialogue:
            ms = [m for m in ms if m["role"] in ("heather", "user")
                  and m["source"] in ("chat", "voice", "voice_unsure", "deep", "initiative", "followup", "duty")]
        return ms[-limit:]

    def message(self, mid):
        return next((m for m in self.msgs if m["id"] == mid), None)

    def unread_count(self):
        return 0

    def last_message(self, role=None):
        ms = [m for m in self.msgs if role is None or m["role"] == role]
        return ms[-1] if ms else None

    def contacts_on(self, ts):
        day = datetime.fromtimestamp(ts).date()
        return sum(1 for m in self.msgs if m["role"] == "heather" and m["source"] in ("initiative", "followup")
                   and datetime.fromtimestamp(m["ts"]).date() == day)

    def reactions_recent(self, limit=30):
        return []

    # события
    def add_event(self, kind, data=None, ts=None):
        self.events.append({"ts": ts or time.time(), "kind": kind, "data": data or {}})

    def observe_study_work_turn(self, message_id, kind):
        priority = ("ordinary_tool", "slow_success", "tool_error")
        for row in self.events:
            if row["kind"] == "study.work_turn" and row["data"].get("message_id") == message_id:
                if priority.index(kind) > priority.index(row["data"]["kind"]):
                    row["data"]["kind"] = kind
                return
        self.add_event("study.work_turn", {"message_id": message_id, "kind": kind})

    def events_since(self, ts, limit=400):
        return [e for e in self.events if e["ts"] >= ts][-limit:]


class FakeVoice:
    available = True

    def __init__(self):
        self.spoken = []
        self.queued = []
        self.remotes = []

    def begin(self, queue=False, remote=None):
        return None

    def speak(self, text, queue=False, remote=None):
        self.spoken.append(text)
        self.queued.append(queue)
        self.remotes.append(remote)

    speaking = False
    remote_player = None

    def stop(self):
        pass

    async def chime(self, _v):
        pass


def make_core(**over) -> Core:
    core = Core.__new__(Core)
    try:
        core.loop = asyncio.get_running_loop()
    except RuntimeError:                     # синхронный тест — цикл не нужен
        core.loop = None
    core.turn_lock = asyncio.Lock()
    core.ui = FakeUI()
    core.store = FakeStore()
    core.voice = FakeVoice()
    core.prefs = dict(config.DEFAULT_PREFS)
    core.mode = "text"
    core.recording = False
    core.away = False
    core.away_since = 0.0
    core.view = "chat"
    core.busy = False
    core.outputs = []
    core.recent = []
    core.stopping = False
    core._backlog = []
    core.last_triage = 0.0
    core.rotate_session = False
    core.restart_chat = False
    core.turn_atts = None
    core.speech = None
    core.speech_wanted = False
    core.turn_service = False
    core.turn_final = ""
    core.turn_finish = None
    core.turn_failed = False
    core.turn_source = ""
    core.turn_slept = False
    core.slept_mid_turn = False
    core.suspend_after_turn = False
    core.deep_proc = None
    core.last_finish_summary = ""
    core.next_pulse_at = 0.0
    core.chat = None
    core.duty_pending = {}
    core.on_phone = False
    core.sleeping = False
    core.deep_idle = False
    # журнал дописок — во временный файл, не в настоящий state/
    core.followup = Followup(core, journal=Path(tempfile.mkdtemp(prefix="hz-fu-")) / "followups.jsonl")
    # журнал авторежима — тоже во временный файл
    core.autorun = Autorun(core, journal=Path(tempfile.mkdtemp(prefix="hz-ar-")) / "autorun.jsonl")
    core.turn_abort = False

    async def _no_real_model():
        # страховка: тест, забывший подставить свой system_turn или _ensure_chat,
        # не должен запускать настоящую модель с её папкой и инструментами
        raise AssertionError("лёгкое ядро не запускает настоящую модель: подставь свой "
                             "system_turn / _ensure_chat")

    core._ensure_chat = _no_real_model
    core.urgent_seen = {}
    core.last_activity = 0.0
    core._last_activity_saved = 0.0
    core.listener = None
    core.listen_gen = 0
    core.listen_state = "off"
    core.screen_locked = False
    core.audio_playing = 0
    core.hushed = False
    core.turn_msg_id = None
    core.hush_turn = False
    core.phone = None
    core.voice_src = None
    core.on_phone = False
    core.phone_dev = None
    core.cards = {}
    for k, v in over.items():
        setattr(core, k, v)
    return core
