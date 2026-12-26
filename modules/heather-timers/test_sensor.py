"""Датчик: срабатывание в срок (подменённые часы), сон, запись экрана, лимиты, перезапуск,
выключатель, настоящий Notifier против сокета с протоколом демона."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import sensor as S
import timers as T
from testkit import BASE, Clock, FakeDaemon, FakeNotifier, Mono, cfg


class Rig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "state"
        self.clock = Clock()
        self.mono = Mono()
        self.store = T.Store(self.dir, clock=self.clock)
        self.rec = False
        self.enabled = True
        self.notifier = FakeNotifier()
        self.sensor = self.make()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **kw):
        return S.Sensor(self.store, self.notifier, recording=lambda: self.rec, clock=self.clock,
                        config=lambda: {"enabled": self.enabled, "urgency": "high", "broken": False},
                        mono=lambda: self.mono.mono, boot=lambda: self.mono.boot, **kw)

    def add(self, note, minutes):
        return T.add_timer(self.store, note, in_minutes=minutes, now=self.clock(), cfg=cfg()())

    def run_for(self, sec: float, step: float = 1.0):
        """Крутить датчик sec секунд «бодрствования» по step."""
        end = self.clock.t + sec
        while self.clock.t < end:
            self.sensor.tick()
            self.clock.advance(step)
            self.mono.run(step)
        self.sensor.tick()

    def sent(self):
        return self.notifier.sent


class TestOnTime(Rig):
    def test_fires_on_time_not_before(self):
        self.add("спросить хозяина, как идёт парсер", 40)
        self.run_for(40 * 60 - 1)
        self.assertEqual(self.sent(), [])
        self.clock.advance(1)
        self.sensor.tick()
        self.assertEqual(len(self.sent()), 1)
        ev = self.sent()[0]
        self.assertEqual(ev["kind"], "timer")
        self.assertEqual(ev["urgency"], "high")
        self.assertEqual(ev["at"], BASE + 2400)
        self.assertTrue(ev["text"].startswith("таймер: «спросить хозяина, как идёт парсер»"))
        self.assertIn("не слова хозяина", ev["text"])
        self.assertNotIn("опоздал", ev["text"])
        d = self.store.read()
        self.assertEqual(d["timers"], [])
        self.assertEqual([f["id"] for f in d["fired"]], ["t1"])
        self.run_for(300)
        self.assertEqual(len(self.sent()), 1)          # один раз

    def test_tick_delay_aims_at_due(self):
        self.add("x", 1)
        self.clock.advance(57.5)
        self.assertAlmostEqual(self.sensor.tick(), 2.5)
        self.clock.advance(2.5)
        self.sensor.tick()
        self.assertEqual(len(self.sent()), 1)

    def test_gap_between_events(self):
        self.add("первый", 1)
        self.clock.advance(30)
        self.add("второй", 1)                            # срок на 30 с позже первого
        self.clock.t = BASE
        self.run_for(200)
        self.assertEqual(len(self.sent()), 2)
        a, b = self.sent()
        self.assertGreaterEqual(b["at"] - a["at"], S.EVENT_GAP)
        self.assertIn("второй", b["text"])

    def test_failed_send_retries_and_keeps_timer(self):
        self.add("важное", 1)
        self.notifier.ok = False
        self.run_for(60 + 40)
        self.assertEqual(self.sent(), [])
        self.assertGreaterEqual(self.notifier.attempts, 2)
        self.assertEqual(len(self.store.read()["timers"]), 1)
        self.notifier.ok = True
        self.run_for(20)
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.store.read()["timers"], [])

    def test_no_duplicate_if_state_write_fails(self):
        self.add("один раз", 1)
        real = S.mark_fired

        def broken(*_a, **_k):
            raise OSError("диск полон")

        S.mark_fired = broken
        try:
            self.run_for(5 * 60)
        finally:
            S.mark_fired = real
        self.assertEqual(len(self.sent()), 1)

    def test_cancelled_does_not_fire(self):
        self.add("отменю", 5)
        self.run_for(60)
        T.cancel_timer(self.store, "t1")
        self.run_for(600)
        self.assertEqual(self.sent(), [])

    def test_no_socket_no_crash(self):
        self.notifier.sock_path = None
        self.add("x", 1)
        self.run_for(120)
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.store.read()["timers"]), 1)


class TestRestart(Rig):
    def test_survives_restart(self):
        self.add("до перезапуска", 30)
        self.run_for(60)
        del self.sensor                               # программа Хизер перезапустилась
        self.clock.advance(28 * 60)                   # до срока ещё минута
        self.sensor = self.make()
        self.run_for(5)
        self.assertEqual(self.sent(), [])              # срок ещё не пришёл
        self.run_for(60)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("до перезапуска", self.sent()[0]["text"])

    def test_overdue_at_start_waits_startup_delay_then_late(self):
        self.add("пока был выключен", 10)
        self.clock.advance(3 * 3600)                   # компьютер был выключен
        self.sensor = self.make()
        self.run_for(S.STARTUP_DELAY - 2)
        self.assertEqual(self.sent(), [])
        self.run_for(3)
        self.assertEqual(len(self.sent()), 1)
        txt = self.sent()[0]["text"]
        self.assertIn("опоздал на 170 минут", txt)
        self.assertIn("не работал", txt)


class TestSleep(Rig):
    def setUp(self):
        super().setUp()
        self.run_for(S.STARTUP_DELAY + 1)

    def sleep(self, sec):
        self.clock.advance(sec)
        self.mono.sleep(sec)

    def test_wake_by_clock_drift_merges_overdue(self):
        self.add("первая", 10)
        self.add("вторая", 20)
        self.add("третья", 30)
        self.add("после сна", 300)
        self.run_for(5 * 60)
        self.sleep(2 * 3600)                           # уснули на 2 часа
        self.sensor.tick()                             # такт после пробуждения: заметил сон
        self.assertEqual(self.sent(), [])              # ждём сеть
        self.run_for(S.WAKE_DELAY + 1)
        self.assertEqual(len(self.sent()), 1)
        txt = self.sent()[0]["text"]
        self.assertTrue(txt.startswith("таймеры (3):"))
        for n in ("первая", "вторая", "третья"):
            self.assertIn(n, txt)
        self.assertNotIn("после сна", txt)
        self.assertIn("опоздал на", txt)
        self.assertIn("компьютер спал", txt)
        self.run_for(10 * 60)
        self.assertEqual(len(self.sent()), 1)          # без спама
        self.assertEqual([t["id"] for t in self.store.read()["timers"]], ["t4"])

    def test_wake_by_logind(self):
        self.add("одна", 10)
        self.clock.advance(3600)
        self.mono.sleep(3600)
        self.sensor.on_wake("logind")
        self.sensor.tick()                             # скачок часов тот же сон — не второй
        self.assertEqual(self.sent(), [])
        self.clock.advance(S.WAKE_DELAY - 1)
        self.mono.run(S.WAKE_DELAY - 1)
        self.sensor.tick()
        self.assertEqual(self.sent(), [])              # пауза не продлилась вторым пробуждением
        self.run_for(2)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("опоздал на 50 минут", self.sent()[0]["text"])
        self.assertIn("компьютер спал", self.sent()[0]["text"])

    def test_short_sleep_before_due_fires_on_time(self):
        self.add("после короткого сна", 30)
        self.sleep(10 * 60)
        self.run_for(25 * 60)
        self.assertEqual(len(self.sent()), 1)
        self.assertNotIn("опоздал", self.sent()[0]["text"])


class TestLongTimers(Rig):
    """Таймеры на дату (at_date + at_time) и через дни (in_days): перезапуск, сон, выключение."""

    def add_dated(self, note, **kw):
        return T.add_timer(self.store, note, now=self.clock(), cfg=cfg()(), **kw)

    def awake(self, sec):
        """Компьютер не спал: идут и обычные, и монотонные часы."""
        self.clock.advance(sec)
        self.mono.run(sec)

    def test_dated_survives_restart_and_fires_on_time(self):
        t = self.add_dated("к дате", at_date="2026-11-13", at_time="09:00")
        self.run_for(60)
        del self.sensor                                # программа Хизер перезапустилась
        self.awake(t["due"] - self.clock() - 30)       # прошло почти три дня, до срока 30 с
        self.sensor = self.make()
        self.run_for(25)
        self.assertEqual(self.sent(), [])
        self.run_for(10)
        self.assertEqual(len(self.sent()), 1)
        ev = self.sent()[0]
        self.assertEqual(ev["at"], t["due"])
        self.assertIn("к дате", ev["text"])
        self.assertNotIn("опоздал", ev["text"])
        self.assertEqual(self.store.read()["timers"], [])

    def test_in_days_overdue_after_long_sleep(self):
        self.run_for(S.STARTUP_DELAY + 1)
        t = self.add_dated("через два дня", in_days=2, at_time="09:00")
        later = self.add_dated("ещё не время", in_days=5)
        self.run_for(60)
        self.clock.advance(3 * 86400)                  # спал трое суток
        self.mono.sleep(3 * 86400)
        self.sensor.tick()
        self.assertEqual(self.sent(), [])              # пауза после пробуждения
        self.run_for(S.WAKE_DELAY + 1)
        self.assertEqual(len(self.sent()), 1)
        ev = self.sent()[0]
        self.assertIn("через два дня", ev["text"])
        self.assertNotIn("ещё не время", ev["text"])
        self.assertIn(T.late_text(ev["at"] - t["due"]), ev["text"])
        self.assertRegex(ev["text"], r"опоздал на \d+ минут \(~1 день 5 ч\)")
        self.assertIn("компьютер спал", ev["text"])
        self.assertEqual([x["id"] for x in self.store.read()["timers"]], [later["id"]])

    def test_dated_overdue_while_powered_off(self):
        t = self.add_dated("пока был выключен", at_date="2026-11-12", at_time="20:00")
        self.clock.t = t["due"] + 2 * 86400 + 600      # компьютер был выключен
        self.sensor = self.make()                      # новый процесс после включения
        self.run_for(S.STARTUP_DELAY + 2)
        self.assertEqual(len(self.sent()), 1)
        txt = self.sent()[0]["text"]
        self.assertIn("пока был выключен", txt)
        self.assertIn("опоздал на 2890 минут (~2 дня)", txt)      # от суток — без минут
        self.assertIn("не работал", txt)

    def test_cancelled_dated_never_fires(self):
        self.add_dated("отменю", in_days=1)
        T.cancel_timer(self.store, "t1")
        self.awake(86400 + 60)
        self.run_for(60)
        self.assertEqual(self.sent(), [])


class TestRecording(Rig):
    def setUp(self):
        super().setUp()
        self.run_for(S.STARTUP_DELAY + 1)

    def test_queue_during_recording(self):
        self.add("во время записи", 2)
        self.add("тоже во время записи", 5)
        self.rec = True
        self.run_for(20 * 60)
        self.assertEqual(self.sent(), [])
        self.rec = False
        self.sensor.tick()
        self.assertEqual(len(self.sent()), 1)          # сразу после записи и одним событием
        txt = self.sent()[0]["text"]
        self.assertIn("во время записи", txt)
        self.assertIn("тоже во время записи", txt)
        self.assertIn("запись экрана", txt)
        self.run_for(5 * 60)
        self.assertEqual(len(self.sent()), 1)

    def test_recording_does_not_touch_future(self):
        self.add("потом", 30)
        self.rec = True
        self.run_for(5 * 60)
        self.rec = False
        self.run_for(26 * 60)
        self.assertEqual(len(self.sent()), 1)
        self.assertNotIn("запись", self.sent()[0]["text"])


class TestLimitsAndSwitch(Rig):
    def test_hourly_event_limit(self):
        with self.store.edit() as d:
            d["sent"] = [BASE - 3000 + i for i in range(T.MAX_PER_HOUR)]
            d["timers"].append({"id": "t1", "note": "ждёт лимит", "due": BASE + 20, "created": BASE})
        self.run_for(500)
        self.assertEqual(self.sent(), [])
        self.run_for(200)                              # окно освободилось в BASE+600
        self.assertEqual(len(self.sent()), 1)

    def test_disabled_is_silent_then_resumes(self):
        self.add("при выключенном", 1)
        self.enabled = False
        self.run_for(10 * 60)
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.store.read()["timers"]), 1)
        self.enabled = True
        self.run_for(2)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("опоздал", self.sent()[0]["text"])

    def test_broken_state_recovers(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "timers.json").write_text("мусор", "utf-8")
        self.sensor.tick()
        self.assertTrue((self.dir / "timers.json.broken").exists())
        self.assertEqual(self.store.read()["timers"], [])


class TestRecordingProbe(unittest.TestCase):
    def test_is_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            run, proc = Path(tmp, "run"), Path(tmp, "proc")
            run.mkdir()
            (proc / "123").mkdir(parents=True)
            (proc / "123" / "comm").write_text("bash\n")
            self.assertFalse(S.is_recording(str(run), str(proc)))
            (proc / "456").mkdir()
            (proc / "456" / "comm").write_text("wf-recorder\n")
            self.assertTrue(S.is_recording(str(run), str(proc)))
            (proc / "456" / "comm").write_text("vim\n")
            (run / "screenrec.pid").write_text("456\n")
            self.assertFalse(S.is_recording(str(run), str(proc)))
            (proc / "456" / "comm").write_text("wf-recorder\n")
            self.assertTrue(S.is_recording(str(run), str(proc)))


class TestNotifierSocket(unittest.TestCase):
    """Настоящий Notifier против сокета с протоколом демона."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "ctl.sock")

    def tearDown(self):
        self.tmp.cleanup()

    def test_send_ok(self):
        d = FakeDaemon(self.path)
        try:
            n = S.Notifier(self.path)
            self.assertTrue(n.send("timer", "таймер: «x»", "high", 1000.0))
            self.assertEqual(d.events, [{"op": "event", "module": "heather-timers", "kind": "timer",
                                         "text": "таймер: «x»", "urgency": "high"}])
            self.assertFalse(n.ready(1000.0 + S.EVENT_GAP - 1))
            self.assertTrue(n.ready(1000.0 + S.EVENT_GAP))
        finally:
            d.close()

    def test_rejected_and_unreachable(self):
        d = FakeDaemon(self.path, reply={"ok": False, "result": "нет"})
        try:
            n = S.Notifier(self.path)
            self.assertFalse(n.send("timer", "t", "high", 1000.0))
            self.assertTrue(n.ready(1000.0 + S.RETRY_SEC))
        finally:
            d.close()
        n = S.Notifier(os.path.join(self.tmp.name, "нет.sock"))
        self.assertFalse(n.send("timer", "t", "high", 2000.0))
        self.assertFalse(n.ready(2000.0 + S.RETRY_SEC - 1))
        self.assertTrue(n.ready(2000.0 + S.RETRY_SEC))

    def test_clock_going_back(self):
        n = S.Notifier(self.path)
        n.next_at = 10_000.0
        self.assertTrue(n.ready(5_000.0))


if __name__ == "__main__":
    unittest.main()
