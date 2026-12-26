"""Проверки пробуждений на локальных примерах."""

import unittest
from unittest import mock

from heather import brain
from tests.fakecore import make_core


def haiku(wake, reason, **extra):
    data = {"wake": wake, "urgency": "normal", "reason": reason, **extra}
    return {"text": "", "data": data, "raw": {}, "session_id": None}


class WakeMemoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.core = make_core()
        self.prompts = []
        self.turns = []

        async def run_turn(content, source, deep=False):
            self.turns.append((source, content))
            return self.reply

        self.core.run_turn = run_turn
        self.reply = ""

    def patch_haiku(self, *answers):
        answers = list(answers)

        async def oneshot(prompt, **kw):
            self.prompts.append(prompt)
            return answers.pop(0)

        return mock.patch.object(brain.claude, "oneshot", side_effect=oneshot)

    async def test_quiet_decision_is_remembered_and_seen_next_time(self):
        with self.patch_haiku(haiku(False, "он сосредоточен, писать незачем"),
                              haiku(False, "всё так же")):
            await self.core.triage("pulse", "плановая проверка")
            self.core.last_triage = 0
            await self.core.triage("pulse", "плановая проверка")
        wakes = self.core._wakes()
        self.assertEqual([w["decision"] for w in wakes], ["тихо", "тихо"])
        self.assertIn("он сосредоточен", self.prompts[1])           # вторая видит первую
        self.assertIn("Прошлые проверки нервной системы", self.prompts[1])

    async def test_wake_outcome_written_and_passed_to_her(self):
        self.reply = "Пауза в занятии. Разомнёмся?"
        with self.patch_haiku(haiku(True, "третий час без перерыва")):
            await self.core.triage("pulse", "плановая проверка")
        w = self.core._wakes()[-1]
        self.assertEqual(w["decision"], "разбудила")
        self.assertIn("написала хозяину", w["outcome"])
        self.assertIn("Разомнёмся", w["outcome"])
        source, content = self.turns[0]
        self.assertEqual(source, "initiative")
        self.assertIn("Прошлые пробуждения", content)

    async def test_silent_outcome(self):
        self.reply = ""
        self.core.last_finish_summary = "посмотрела, он в игре — не стала мешать"
        with self.patch_haiku(haiku(True, "давно не говорили")):
            await self.core.triage("pulse", "плановая проверка")
        self.assertEqual(self.core._wakes()[-1]["outcome"],
                         "промолчала (посмотрела, он в игре — не стала мешать)")

    async def test_limit_outcome(self):
        self.core.prefs["initiative_limit"] = 1
        self.core.store.add_message("heather", "раньше", source="initiative")
        with self.patch_haiku(haiku(True, "повод")):
            await self.core.triage("pulse", "плановая проверка")
        self.assertEqual(self.turns, [])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.core._wakes(), [])

    async def test_events_since_last_wake(self):
        import time
        self.core.store.add_event("focus", {"app": "kitty", "title": "старое"}, ts=time.time() - 7200)
        self.core.store.set(brain.WAKE_BOUNDARY_KEY, time.time() - 600)
        self.core.store.add_event("focus", {"app": "steam", "title": "Diablo II"})
        text = self.core.moment_text(for_nerves=True)
        self.assertIn("Diablo II", text)
        self.assertNotIn("старое", text)                            # до прошлой проверки

    async def test_duty_records_wake(self):
        self.reply = ""
        await self.core.duty("gearcube-guard", "[дежурство от модуля gearcube-guard — это не хозяин] "
                                               "Вероятно, ушёл. Куб крутится.\nПисать не нужно.")
        w = self.core._wakes()[-1]
        self.assertEqual(w["kind"], "дежурство gearcube-guard")
        self.assertEqual(w["outcome"], "промолчала")
        self.assertIn("Вероятно, ушёл", w["reason"])

    async def test_failed_turn_is_not_silence(self):
        async def broken(content, source, deep=False):
            self.core.turn_failed = True
            return ""

        self.core.run_turn = broken
        with self.patch_haiku(haiku(True, "повод")):
            await self.core.triage("pulse", "плановая проверка")
        self.assertTrue(self.core._wakes()[-1]["outcome"].startswith("не дошло: сбой"))

    async def test_pulse_survives_exception(self):
        import time
        calls = []

        async def bad_tick():
            calls.append(1)
            raise RuntimeError("sqlite busy")

        self.core._pulse_tick = bad_tick
        self.core.next_pulse_at = time.time() - 1
        real_sleep = brain.asyncio.sleep
        n = {"i": 0}

        async def sleep(_s):
            n["i"] += 1
            if n["i"] > 2:
                self.core.stopping = True
            await real_sleep(0)

        with mock.patch.object(brain.asyncio, "sleep", side_effect=sleep):
            self.core.store.set(brain.NEXT_PULSE_KEY, 0)
            await self.core._pulse_loop()
        self.assertGreaterEqual(len(calls), 2)                  # цикл пережил исключение

    async def test_keeps_last_twelve(self):
        for i in range(20):
            self.core._add_wake("pulse", "тихо", f"п{i}")
        wakes = self.core._wakes()
        self.assertEqual(len(wakes), brain.WAKES_KEEP)
        self.assertEqual(wakes[-1]["reason"], "п19")


if __name__ == "__main__":
    unittest.main()
