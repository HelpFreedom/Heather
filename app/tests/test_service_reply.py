"""Проверки фильтрации служебных ответов с подставным процессом."""

import asyncio
import unittest
from unittest import mock

from heather import brain, claude, config
from tests.fakecore import FakeStore
from heather.brain import Core, service_reply


# ---------------------------------------------------------------- поддельный поток claude
def text_block(t):
    return [{"type": "stream_event", "event": {"type": "content_block_start",
                                               "content_block": {"type": "text"}}},
            {"type": "stream_event", "event": {"type": "content_block_delta",
                                               "delta": {"type": "text_delta", "text": t}}},
            {"type": "stream_event", "event": {"type": "content_block_stop"}}]


def tool_block(name):
    return [{"type": "stream_event", "event": {"type": "content_block_start",
                                               "content_block": {"type": "tool_use", "name": name}}},
            {"type": "stream_event", "event": {"type": "content_block_stop"}}]


RESULT = [{"type": "result", "subtype": "success", "is_error": False}]


class FakeStdin:
    def write(self, _b):
        pass

    async def drain(self):
        pass


class FakeProc:
    returncode = None
    pid = 0
    stdin = FakeStdin()


def fake_chat(events):
    chat = claude.ChatProcess(model="fake", system_prompt="", session_id="s", resume=True)
    chat.proc = FakeProc()
    for e in events:
        chat._q.put_nowait(e)
    return chat


# ---------------------------------------------------------------- лёгкое ядро
class FakeUI:
    def __init__(self):
        self.pushed = []

    def push(self, obj):
        self.pushed.append(obj)

    def set_tray(self, **_kw):
        pass


class FakeVoice:
    available = True

    def __init__(self):
        self.spoken = []

    def begin(self, queue=False, remote=None):
        return None

    def speak(self, text, queue=False, remote=None):
        self.spoken.append(text)

    def stop(self):
        pass

    async def chime(self, _v):
        pass


def make_core():
    core = Core.__new__(Core)
    core.turn_lock = asyncio.Lock()
    core.ui = FakeUI()
    core.store = FakeStore()
    core.prefs = dict(config.DEFAULT_PREFS)
    core.followup = mock.Mock()          # дописки здесь не проверяются (test_followup.py)
    core.autorun = mock.Mock()           # авторежим — в test_autorun.py
    core.autorun.actions = []
    core.turn_abort = False

    async def _no_real_model():
        raise AssertionError("лёгкое ядро не запускает настоящую модель")

    core._ensure_chat = _no_real_model
    core.voice = FakeVoice()
    core.mode = "both"                  # голосовой режим — проверить, что промежуточное не звучит
    core.recording = False
    core.view = "chat"                  # окно открыто: показ — без пузырей и звуков
    core.busy = False
    core.rotate_session = False
    core.restart_chat = False
    core.turn_atts = None
    core.speech = None
    core.speech_wanted = False
    core.turn_service = False
    core.turn_final = ""
    core.chat = None
    core.last_activity = 0.0
    core._last_activity_saved = 0.0
    core.phone = None
    core.voice_src = None
    return core


class ServiceTurnTest(unittest.IsolatedAsyncioTestCase):
    async def test_initiative_announces_and_schedules_the_next_check(self):
        core = make_core()
        core.schedule_pulse = mock.Mock(return_value=60.0)

        async def attempt(*_args):
            await core.tool("chat", "finish_wake", {"silent": False, "message": "Беру дело обратно в работу.",
                                                    "next_check_minutes": 60})
            return "Приступаю к исполнению."

        core._turn_with_retry = attempt
        self.assertEqual(await core.run_turn("Обновились настройки.", source="initiative"),
                         "Беру дело обратно в работу.")
        self.assertFalse(core.turn_finish["silent"])
        core.schedule_pulse.assert_called_once_with(60, "Хизер")

    async def turn(self, source, events):
        core = make_core()
        chat = fake_chat(events)
        core.store.set("session_id", chat.session_id)

        async def ensure_chat():
            return chat

        core._ensure_chat = ensure_chat
        returned = await core.run_turn("[служебное] проверка", source=source)
        heather = [m for m in core.store.msgs if m["role"] == "heather"]
        deltas = [p for p in core.ui.pushed if p.get("type") == "delta"]
        return core, returned, heather, deltas

    # (а) промежуточный текст + финальное «—» → в чат ничего
    async def test_a_intermediate_then_dash_is_silent(self):
        ev = (text_block("Он на месте, куб оставляю.") + tool_block("mcp__mod__presence_clear")
              + text_block("—") + RESULT)
        core, ret, msgs, deltas = await self.turn("duty", ev)
        self.assertEqual(msgs, [])
        self.assertEqual(ret, "")
        self.assertEqual(deltas, [])                      # и в живой ленте не мелькнуло
        self.assertEqual(core.voice.spoken, [])           # и вслух не прозвучало

    async def test_a2_same_for_nervous_system(self):
        ev = text_block("Он на месте.") + tool_block("moment") + text_block("—") + RESULT
        core, ret, msgs, deltas = await self.turn("initiative", ev)
        self.assertEqual(msgs, [])
        self.assertEqual(deltas, [])

    # (б) промежуточный текст + финальный текст без метки: в дежурстве — ничего
    async def test_b_duty_final_without_mark_is_silent(self):
        ev = (text_block("Смотрю камеру.") + tool_block("presence_snapshot")
              + text_block("Он на месте, освещённый экраном.") + RESULT)
        core, ret, msgs, deltas = await self.turn("duty", ev)
        self.assertEqual(msgs, [])
        self.assertEqual(core.voice.spoken, [])

    async def test_b2_initiative_shows_only_final(self):
        ev = (text_block("Проверю, сколько он сидит.") + tool_block("moment")
              + text_block("Пауза в занятии. Разомнёмся?") + RESULT)
        core, ret, msgs, deltas = await self.turn("initiative", ev)
        self.assertEqual([m["text"] for m in msgs], ["Пауза в занятии. Разомнёмся?"])
        self.assertEqual(deltas, [])
        self.assertEqual(core.voice.spoken, ["Пауза в занятии. Разомнёмся?"])

    # (в) финальный текст с меткой → доходит (метка срезается)
    async def test_c_duty_final_with_mark_reaches(self):
        ev = (text_block("Пробую камеру.") + tool_block("presence_snapshot")
              + text_block("Хозяину: камера не отвечает, куб не трогаю.") + RESULT)
        core, ret, msgs, deltas = await self.turn("duty", ev)
        self.assertEqual([m["text"] for m in msgs], ["камера не отвечает, куб не трогаю."])
        self.assertEqual(ret, "камера не отвечает, куб не трогаю.")
        self.assertNotIn("Пробую камеру", msgs[0]["text"])

    # (г) обычное сообщение хозяина: промежуточный текст по-прежнему виден
    async def test_d_owner_chat_keeps_intermediate(self):
        ev = (text_block("Сейчас посмотрю журнал.") + tool_block("Bash")
              + text_block("Сборка упала на линковке.") + RESULT)
        core, ret, msgs, deltas = await self.turn("chat", ev)
        self.assertEqual([m["text"] for m in msgs],
                         ["Сейчас посмотрю журнал.\n\nСборка упала на линковке."])
        self.assertTrue(deltas)                           # живая лента работает
        self.assertIn("Сейчас посмотрю журнал.", deltas[-1]["text"])

    async def test_chat_reports_content_filter_without_retry(self):
        error = "API Error: 400 [1301][System detected potentially unsafe or sensitive content]"
        for field, value, partial in (("result", error, []),
                                      ("error", {"code": 1301}, []),
                                      ("errors", [error], text_block("Начало ответа"))):
            with self.subTest(field=field):
                core = make_core()
                core.store.set("session_id", "s")
                core.session_ctx = 42
                core.chat = fake_chat(partial + [{"type": "result", "is_error": True, field: value}])
                stop = core.chat.stop = mock.AsyncMock()
                core._ensure_chat = mock.AsyncMock(
                    side_effect=[core.chat, AssertionError("Отклонённый запрос отправлен повторно")])

                with self.assertLogs("heather.brain", level="ERROR") as log:
                    returned = await core.run_turn("привет", source="chat")

                self.assertEqual(returned, "")
                core._ensure_chat.assert_awaited_once()
                stop.assert_awaited_once()
                self.assertTrue(core.turn_failed)
                self.assertIsNone(core.chat)
                self.assertIsNone(core.store.get("session_id"))
                self.assertEqual(core.store.get("session_ctx"), 0)
                self.assertIn("1301", log.output[0])
                self.assertEqual([(m["role"], m["text"]) for m in core.store.msgs],
                                 [("note", "Провайдер применил фильтр содержимого (1301). "
                                   "Переписка сохранена. Последнее сообщение целиком, включая текст "
                                   "и вложения, исключено из нового контекста. Можешь продолжить разговор.")])

    async def test_service_content_filter_discards_session_quietly(self):
        event = {"type": "result", "is_error": True, "result": "API Error: 400 [1301]"}
        with self.assertLogs("heather.brain", level="ERROR"):
            core, returned, messages, _ = await self.turn("initiative", [event])
        self.assertEqual(returned, "")
        self.assertEqual(messages, [])
        self.assertEqual(core.store.msgs, [])
        self.assertIsNone(core.store.get("session_id"))


class ServiceReplyTest(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(service_reply("duty", "—"), "")
        self.assertEqual(service_reply("duty", ""), "")
        self.assertEqual(service_reply("duty", "Он на месте.\n—"), "")       # «—» последней строкой
        self.assertEqual(service_reply("duty", "Он на месте."), "")
        self.assertEqual(service_reply("duty", "**Хозяину:** куб не слушается"), "куб не слушается")
        self.assertEqual(service_reply("duty", "хозяину: камера молчит"), "камера молчит")
        self.assertEqual(service_reply("initiative", "—"), "")
        self.assertEqual(service_reply("initiative", "Привет! Как обед?"), "Привет! Как обед?")
        self.assertEqual(service_reply("initiative", "Хозяину: Привет"), "Привет")
        self.assertEqual(service_reply("inner", "Модуль готов."), "Модуль готов.")

    def test_mark_only_at_start(self):
        self.assertEqual(service_reply("duty", "Всё хорошо, Хозяину: не писать"), "")


if __name__ == "__main__":
    unittest.main()
