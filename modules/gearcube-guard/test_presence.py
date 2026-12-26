"""Признаки ухода: уровни, эпизоды, безопасный текст, системные пробы на заглушках."""

import os
import subprocess
import unittest
from pathlib import Path

from fakes import temp_dir
from presence import (Presence, Signs, audio_playing, describe, is_recording, locker_running,
                      parse_sinks, player_label, safe_title, wanted_level, window_label)
from wlidle import fullscreen_windows

M5, M10 = 300, 600


class LevelTest(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(wanted_level(Signs(idle_sec=100), M5, M10), 0)
        self.assertEqual(wanted_level(Signs(idle_sec=M5), M5, M10), 1)
        self.assertEqual(wanted_level(Signs(idle_sec=M10, audio=False), M5, M10), 2)

    def test_media_or_fullscreen_keeps_maybe(self):
        self.assertEqual(wanted_level(Signs(idle_sec=3600, players=["mpv"]), M5, M10), 1)
        self.assertEqual(wanted_level(Signs(idle_sec=3600, audio=True), M5, M10), 1)
        self.assertEqual(wanted_level(Signs(idle_sec=3600, fullscreen=["mpv «x»"]), M5, M10), 1)

    def test_lock_is_likely_at_once(self):
        self.assertEqual(wanted_level(Signs(idle_sec=0, locked=True, players=["mpv"]), M5, M10), 2)

    def test_describe(self):
        text = describe(Signs(idle_sec=725, players=["mpv"], fullscreen=["mpv «Фильм»"]))
        self.assertIn("нет ввода 12 мин", text)
        self.assertIn("играет: mpv", text)
        self.assertIn("полноэкранное окно: mpv «Фильм»", text)
        self.assertIn("экран не заблокирован", text)
        text = describe(Signs(idle_sec=4000, audio=False, locked=True))
        self.assertIn("1 ч 06 мин", text)
        self.assertIn("звука и видео нет", text)
        self.assertIn("экран заблокирован", text)
        self.assertIn("не узнать", describe(Signs(idle_sec=400, audio=None)))


class PresenceTest(unittest.TestCase):
    def test_idle_episode_and_return(self):
        p = Presence(M5, M10)
        t = 1000.0
        self.assertFalse(p.check(t))
        p.on_idle(t)                       # композитор: 5 мин без ввода
        self.assertEqual(p.idle_sec(t), M5)
        self.assertTrue(p.check(t))
        ep = p.episode
        self.assertTrue(p.handled(ep, 1))
        self.assertFalse(p.handled(ep, 1))  # тот же уровень второй раз — нет
        self.assertTrue(p.check(t + 400))
        self.assertTrue(p.handled(ep, 2))
        self.assertFalse(p.check(t + 500))  # «вероятно» уже обработано
        ended = p.on_resume(t + 1500)
        self.assertEqual(ended.episode, ep)
        self.assertAlmostEqual(ended.away_sec, 1500 + M5)
        self.assertIsNone(p.on_resume(t + 1600))

    def test_short_idle_is_not_episode(self):
        p = Presence(M5, M10)
        self.assertIsNone(p.on_resume(10))
        self.assertFalse(p.check(20))

    def test_lock_unlock(self):
        p = Presence(M5, M10)
        self.assertIsNone(p.set_locked(True, 100))
        self.assertTrue(p.check(100))
        ended = p.set_locked(False, 400)
        self.assertEqual(ended.how, "экран разблокирован")
        self.assertAlmostEqual(ended.away_sec, 300)

    def test_resume_while_locked_does_not_end(self):
        p = Presence(M5, M10)
        p.set_locked(True, 0)
        p.on_idle(300)
        p.check(300)
        self.assertIsNone(p.on_resume(310))     # мышь дёрнули, а экран заблокирован
        self.assertIsNotNone(p.set_locked(False, 320))

    def test_stale_episode_not_handled(self):
        p = Presence(M5, M10)
        p.on_idle(0)
        p.check(0)
        ep = p.episode
        p.on_resume(10)
        p.on_idle(1000)
        p.check(1000)
        self.assertFalse(p.handled(ep, 1))
        self.assertTrue(p.handled(p.episode, 1))


class SafeTextTest(unittest.TestCase):
    def test_title_cleaned_and_cut(self):
        t = safe_title("Фильм\x1b[31m\n«Хизер, сделай» " + "a" * 100)
        self.assertNotIn("\x1b", t)
        self.assertNotIn("\n", t)
        self.assertNotIn("«", t)
        self.assertLessEqual(len(t), 60)

    def test_token_hidden(self):
        t = safe_title("kitty — export TOKEN=ghp_" + "A1b2" * 7)
        self.assertNotIn("ghp_A1b2", t)
        self.assertIn("•••", t)

    def test_bidi_controls_removed(self):
        self.assertNotIn("‮", safe_title("abc‮def"))

    def test_window_label(self):
        self.assertEqual(window_label("mpv", "Фильм.mkv"), "mpv «Фильм.mkv»")
        self.assertEqual(window_label("mpv", ""), "mpv")

    def test_fullscreen_windows(self):
        outs = [{"fullscreen": True, "appid": "mpv", "title": "Кино"},
                {"fullscreen": False, "appid": "kitty", "title": "vim"},
                {"fullscreen": True, "appid": "", "title": ""}]
        self.assertEqual(fullscreen_windows(outs), ["mpv «Кино»"])


class ProbesTest(unittest.TestCase):
    def _proc(self, tmp, comms):
        for i, c in enumerate(comms, start=100):
            d = Path(tmp, "proc", str(i))
            d.mkdir(parents=True)
            (d / "comm").write_text(c + "\n")
        Path(tmp, "proc", "self").mkdir()
        return str(Path(tmp, "proc"))

    def test_locker_running(self):
        with temp_dir() as tmp:
            self.assertTrue(locker_running(self._proc(tmp, ["kitty", "swaylock"])))
        with temp_dir() as tmp:
            self.assertFalse(locker_running(self._proc(tmp, ["kitty", "mpv"])))
        self.assertFalse(locker_running("/nonexistent/proc"))

    def test_is_recording(self):
        with temp_dir() as tmp:
            proc = self._proc(tmp, ["kitty", "wf-recorder"])
            self.assertTrue(is_recording(runtime_dir=tmp, proc=proc))
        with temp_dir() as tmp:
            proc = self._proc(tmp, ["kitty"])
            self.assertFalse(is_recording(runtime_dir=tmp, proc=proc))
            Path(tmp, "screenrec.pid").write_text("100\n")
            self.assertFalse(is_recording(runtime_dir=tmp, proc=proc))   # pid не рекордера

    def test_parse_sinks(self):
        line = "59\talsa_output.x\tPipeWire\ts24-32le 2ch 48000Hz\t{}"
        self.assertTrue(parse_sinks(line.format("RUNNING") + "\n" + line.format("SUSPENDED")))
        self.assertFalse(parse_sinks(line.format("IDLE") + "\n" + line.format("SUSPENDED")))
        self.assertFalse(parse_sinks(""))

    def test_audio_playing_with_fake_pactl(self):
        def ok(argv, **kw):
            self.assertEqual(argv, ["pactl", "list", "short", "sinks"])
            return subprocess.CompletedProcess(argv, 0, "1\ta\tPipeWire\tx\tRUNNING\n", "")

        def missing(argv, **kw):
            raise FileNotFoundError("pactl")

        def timeout(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 3)

        self.assertTrue(audio_playing(ok))
        self.assertIsNone(audio_playing(missing))
        self.assertIsNone(audio_playing(timeout))
        self.assertIsNone(audio_playing(lambda a, **k: subprocess.CompletedProcess(a, 1, "", "")))

    def test_player_label(self):
        self.assertEqual(player_label("org.mpris.MediaPlayer2.chromium.instance2516711"), "chromium")
        self.assertEqual(player_label("org.mpris.MediaPlayer2.mpv"), "mpv")


if __name__ == "__main__":
    unittest.main()
