"""Управление кубом: разбор ответа, сухой запуск с поддельной gearcube, таймауты, правила."""

import json
import threading
import time
import unittest
from pathlib import Path

import gear
from fakes import Clock, FakeBoard, calls_of, fake_gearcube, make_controller, temp_dir
from gear import load_config, parse_reply, run_gearcube


class ParseReplyTest(unittest.TestCase):
    def test_ok(self):
        r = parse_reply("OK run=1 rpm=2.50 dir=1 pwr=200 now=2.50   (отправлено пакетов: 1, 0.0 с)\n", "", 0)
        self.assertTrue(r.answered)
        self.assertTrue(r.ok)
        self.assertEqual(r.run, 1)
        self.assertEqual(r.text, "OK run=1 rpm=2.50 dir=1 pwr=200 now=2.50")

    def test_nomega_answered_not_ok(self):
        r = parse_reply("NOMEGA run=0 rpm=2.50 dir=1 pwr=200 now=0.00   (отправлено пакетов: 1, 0.0 с)", "", 1)
        self.assertTrue(r.answered)
        self.assertFalse(r.ok)

    def test_silent(self):
        r = parse_reply("Плата не ответила за 6 с (60 пакетов на 192.168.1.64:4210).", "", 1)
        self.assertFalse(r.answered)
        self.assertFalse(r.ok)
        self.assertIsNone(r.run)

    def test_traceback_and_empty(self):
        r = parse_reply("", "Traceback\nOSError: [Errno 101] Network is unreachable\n", 1)
        self.assertFalse(r.answered)
        self.assertIn("Network is unreachable", r.text)
        r = parse_reply("", "", 2)
        self.assertFalse(r.answered)
        self.assertIn("кодом 2", r.text)

    def test_ok_with_bad_exit_code_is_not_ok(self):
        self.assertFalse(parse_reply("OK run=0", "", 1).ok)

    def test_control_chars_cleaned(self):
        r = parse_reply("OK run=1 \x1b[31mred\x07", "", 0)
        self.assertNotIn("\x1b", r.text)


class DryRunTest(unittest.TestCase):
    """Сухой запуск: настоящий subprocess, но вместо gearcube — поддельный скрипт."""

    def test_ok_stop(self):
        with temp_dir() as tmp:
            exe = fake_gearcube(tmp, "ok")
            r = run_gearcube("stop", exe=exe)
            self.assertTrue(r.ok)
            self.assertEqual(r.run, 0)
            self.assertEqual(calls_of(tmp), ["stop"])

    def test_only_allowed_subcommands(self):
        for bad in ("stop; rm", "", "reboot", "rpm 3"):
            with self.assertRaises(ValueError):
                run_gearcube(bad, exe=Path("/nonexistent"))
        # настройки — только со значением в пределах; у stop/start/status значения нет
        for sub, arg in (("rpm", None), ("rpm", 11), ("rpm", 0.1), ("pwr", 39), ("pwr", 201),
                         ("dir", 0), ("dir", 2), ("stop", 1), ("status", "x")):
            with self.assertRaises(ValueError, msg=(sub, arg)):
                run_gearcube(sub, exe=Path("/nonexistent"), arg=arg)

    def test_settings_dry_run(self):
        with temp_dir() as tmp:
            exe = fake_gearcube(tmp, "ok")
            r = run_gearcube("rpm", exe=exe, arg=3.5)
            self.assertTrue(r.ok)
            self.assertEqual(r.rpm, 3.5)
            r = run_gearcube("pwr", exe=exe, arg=150)
            self.assertEqual(r.pwr, 150)
            r = run_gearcube("dir", exe=exe, arg=-1)
            self.assertEqual(r.dir, -1)
            self.assertEqual(calls_of(tmp), ["rpm=3.5", "pwr=150", "dir=-1"])

    def test_timeout_kills_hung_command(self):
        with temp_dir() as tmp:
            exe = fake_gearcube(tmp, "hang")
            t0 = time.monotonic()
            r = run_gearcube("status", timeout=0.6, exe=exe)
            took = time.monotonic() - t0
            self.assertFalse(r.answered)
            self.assertIn("прервана", r.text)
            self.assertLess(took, 3.0)

    def test_cancel(self):
        with temp_dir() as tmp:
            exe = fake_gearcube(tmp, "hang")
            ev = threading.Event()
            threading.Timer(0.3, ev.set).start()
            t0 = time.monotonic()
            r = run_gearcube("start", timeout=10, cancel=ev, exe=exe)
            self.assertTrue(r.cancelled)
            self.assertLess(time.monotonic() - t0, 3.0)

    def test_missing_command_does_not_crash(self):
        r = run_gearcube("status", exe=Path("/nonexistent/gearcube"))
        self.assertFalse(r.answered)
        self.assertIn("не запустилась", r.text)

    def test_crash_and_nomega(self):
        with temp_dir() as tmp:
            self.assertFalse(run_gearcube("status", exe=fake_gearcube(tmp, "crash")).answered)
        with temp_dir() as tmp:
            r = run_gearcube("status", exe=fake_gearcube(tmp, "nomega"))
            self.assertTrue(r.answered)
            self.assertFalse(r.ok)

    def test_controller_with_dry_run_command(self):
        with temp_dir() as tmp:
            exe = fake_gearcube(tmp, "ok")
            clk = Clock()
            ctl = make_controller(tmp, clk, FakeBoard(clk))
            ctl.runner = lambda sub, timeout=7.0, cancel=None: run_gearcube(sub, timeout, cancel, exe=exe)
            self.assertEqual(ctl.stop().code, "ok")
            self.assertEqual(calls_of(tmp), ["status", "stop"])
            self.assertTrue(ctl.stopped_by_us())


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = temp_dir()
        self.tmp = self._tmp.name
        self.clk = Clock()
        self.board = FakeBoard(self.clk, run=1)
        self.ctl = make_controller(self.tmp, self.clk, self.board)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stop_then_start(self):
        out = self.ctl.stop()
        self.assertEqual(out.code, "ok")
        self.assertEqual(self.board.subs(), ["status", "stop"])
        st = self.ctl.state()
        self.assertTrue(st["stopped_by_us"])
        self.assertEqual(st["stop_reason"], "away")
        self.clk.advance(60)
        out = self.ctl.start()
        self.assertEqual(out.code, "ok")
        self.assertEqual(self.board.subs(), ["status", "stop", "status", "start"])
        self.assertFalse(self.ctl.stopped_by_us())

    def test_manual_stop_is_never_started(self):
        """Хозяин остановил куб сам → stop не шлётся, пометки нет, start не отправляется."""
        self.board.run = 0
        out = self.ctl.stop()
        self.assertEqual(out.code, "already")
        self.assertFalse(self.ctl.stopped_by_us())
        self.clk.advance(60)
        out = self.ctl.start()
        self.assertEqual(out.code, "not_ours")
        self.assertNotIn("start", self.board.subs())
        self.assertNotIn("stop", self.board.subs())

    def test_manual_stop_before_sleep_is_not_started_on_wake(self):
        self.board.run = 0
        self.ctl.sleep_stop(self.clk() + 7.5)
        self.assertFalse(self.ctl.stopped_by_us())
        self.clk.advance(3600)
        out = self.ctl.wake_start()
        self.assertEqual(out.code, "not_ours")
        self.assertEqual(self.board.subs(), ["status"])

    def test_manual_start_clears_our_mark(self):
        """Мы остановили, хозяин запустил руками, потом остановил — запускать уже нельзя."""
        self.ctl.stop()
        self.board.run = 1                  # хозяин запустил сам
        self.clk.advance(60)
        self.ctl.status()
        self.assertFalse(self.ctl.stopped_by_us())
        self.board.run = 0                  # и сам остановил
        self.clk.advance(60)
        self.assertEqual(self.ctl.start().code, "not_ours")
        self.assertNotIn("start", self.board.subs())

    def test_start_when_already_running(self):
        self.ctl.stop()
        self.board.run = 1
        self.clk.advance(60)
        out = self.ctl.start()
        self.assertEqual(out.code, "already")
        self.assertNotIn("start", self.board.subs())
        self.assertFalse(self.ctl.stopped_by_us())

    def test_rate_limit_5s(self):
        self.ctl.stop()
        self.clk.advance(1.0)
        out = self.ctl.start()
        self.assertEqual(out.code, "limited")
        self.assertNotIn("start", self.board.subs())
        self.assertTrue(self.ctl.stopped_by_us())
        self.clk.advance(5.0)
        self.assertEqual(self.ctl.start().code, "ok")

    def test_rate_limit_shared_through_state_file(self):
        """Датчик и сервер инструментов — разные процессы: лимит общий, через state.json."""
        self.ctl.stop()
        other = make_controller(self.tmp, self.clk, self.board)
        self.clk.advance(2)
        self.assertEqual(other.start().code, "limited")

    def test_clock_going_back_does_not_block(self):
        self.ctl.stop()
        self.clk.advance(-3600)
        self.assertEqual(self.ctl.gap_left(), 0.0)

    def test_board_offline_does_not_crash_and_sends_nothing(self):
        self.board.online = False
        out = self.ctl.stop()
        self.assertEqual(out.code, "silent")
        self.assertEqual(self.board.subs(), ["status"])
        self.assertFalse(self.ctl.stopped_by_us())
        self.assertTrue(out.problem)

    def test_disabled(self):
        ctl = make_controller(self.tmp, self.clk, self.board, enabled=False)
        self.assertEqual(ctl.stop().code, "disabled")
        self.assertEqual(ctl.start().code, "disabled")
        self.assertEqual(ctl.sleep_stop(self.clk() + 7).code, "disabled")
        self.assertEqual(self.board.subs(), [])

    def test_journal_written_for_each_command(self):
        self.ctl.stop(note="хозяин ушёл гулять")
        lines = Path(self.tmp, "journal.log").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("status", lines[0])
        self.assertIn("stop", lines[1])
        self.assertIn("уход хозяина", lines[1])
        self.assertIn("гулять", lines[1])
        self.assertIn("OK", lines[1])

    def test_state_file_is_private(self):
        self.ctl.stop()
        mode = Path(self.tmp, "state.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_corrupt_state_file(self):
        Path(self.tmp, "state.json").write_text("{не json")
        self.assertFalse(self.ctl.stopped_by_us())
        self.assertEqual(self.ctl.stop().code, "ok")


class SleepWakeControllerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = temp_dir()
        self.tmp = self._tmp.name
        self.clk = Clock()
        self.board = FakeBoard(self.clk, run=1)
        self.ctl = make_controller(self.tmp, self.clk, self.board)

    def tearDown(self):
        self._tmp.cleanup()

    def test_sleep_stop_marks_and_wake_starts(self):
        out = self.ctl.sleep_stop(self.clk() + 7.5)
        self.assertEqual(out.code, "ok")
        self.assertEqual(self.ctl.state()["stop_reason"], "sleep")
        self.clk.advance(3600)
        out = self.ctl.wake_start()
        self.assertEqual(out.code, "ok")
        self.assertEqual(self.board.subs(), ["status", "stop", "start"])
        self.assertFalse(self.ctl.stopped_by_us())

    def test_sleep_stop_timeouts_fit_budget(self):
        self.ctl.sleep_stop(self.clk() + 7.5)
        (s1, t1, _), (s2, t2, _) = self.board.calls
        self.assertEqual((s1, s2), ("status", "stop"))
        self.assertLessEqual(t1, 2.5)
        self.assertLessEqual(t2, 6.0)

    def test_sleep_stop_respects_deadline(self):
        """Плата молчит: статус ждём не дольше бюджета, stop не шлём, сон не задерживаем."""
        self.board.online = False
        t0 = self.clk()
        out = self.ctl.sleep_stop(t0 + 2.0)
        self.assertEqual(out.code, "silent")
        self.assertEqual(self.board.subs(), ["status"])
        self.assertLessEqual(self.board.calls[0][1], 1.5)
        self.assertLessEqual(self.clk() - t0, 2.0)

    def test_sleep_stop_ignores_rate_limit(self):
        self.ctl.stop()
        self.board.run = 1
        self.clk.advance(1)
        self.assertEqual(self.ctl.sleep_stop(self.clk() + 7.5).code, "ok")

    def test_wake_start_three_attempts_with_gap(self):
        self.ctl.sleep_stop(self.clk() + 7.5)
        self.clk.advance(3600)
        self.board.online = False
        out = self.ctl.wake_start()
        self.assertEqual(out.code, "silent")
        starts = [c for c in self.board.calls if c[0] == "start"]
        self.assertEqual(len(starts), 3)
        for a, b in zip(starts, starts[1:]):
            self.assertGreaterEqual(b[2] - a[2], gear.MIN_GAP)
        self.assertTrue(self.ctl.stopped_by_us())      # Хизер сможет запустить позже

    def test_wake_start_second_attempt_ok(self):
        self.ctl.sleep_stop(self.clk() + 7.5)
        self.clk.advance(3600)
        self.board.fail_starts = 1
        out = self.ctl.wake_start()
        self.assertEqual(out.code, "ok")
        self.assertEqual(self.board.subs().count("start"), 2)

    def test_wake_start_waits_for_gap_after_recent_stop(self):
        self.ctl.sleep_stop(self.clk() + 7.5)
        stop_at = self.board.calls[-1][2]
        self.clk.advance(1)                 # короткий сон
        self.ctl.wake_start()
        start_at = self.board.calls[-1][2]
        self.assertGreaterEqual(start_at - stop_at, gear.MIN_GAP - 0.2)

    def test_wake_start_cancelled(self):
        self.ctl.sleep_stop(self.clk() + 7.5)
        ev = threading.Event()
        ev.set()
        self.assertEqual(self.ctl.wake_start(ev).code, "cancelled")
        self.assertNotIn("start", self.board.subs())

    def test_problem_latch_once_until_ok(self):
        self.assertTrue(self.ctl.problem_latch())
        self.assertFalse(self.ctl.problem_latch())
        self.ctl.status()                   # плата ответила OK
        self.assertTrue(self.ctl.problem_latch())


class ConfigTest(unittest.TestCase):
    def test_defaults_and_clamp(self):
        with temp_dir() as tmp:
            p = Path(tmp, "config.json")
            self.assertTrue(load_config(p)["enabled"])
            p.write_text(json.dumps({"enabled": False, "maybe_away_min": 0, "likely_away_min": 9999}))
            cfg = load_config(p)
            self.assertFalse(cfg["enabled"])
            self.assertEqual(cfg["maybe_away_min"], 1)
            self.assertEqual(cfg["likely_away_min"], 240)
            p.write_text("[1, 2")
            self.assertEqual(load_config(p), gear.DEFAULT_CONFIG)
            p.write_text(json.dumps({"enabled": "no", "maybe_away_min": 20, "likely_away_min": 5}))
            cfg = load_config(p)
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["likely_away_min"], 20)


if __name__ == "__main__":
    unittest.main()
