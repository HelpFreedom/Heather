import errno
import json
import os
import re
import stat
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

import core
import fakes
import v4l2

DAY1 = time.mktime((2026, 11, 10, 8, 0, 0, 0, 0, -1))     # местное утро, далеко от полуночи
DAY2 = time.mktime((2026, 11, 11, 8, 0, 0, 0, 0, -1))


class Config(unittest.TestCase):
    def test_defaults_and_clamps(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "config.json")
            self.assertEqual(core.load_config(p), core.DEFAULTS)
            p.write_text(json.dumps({"keep_sec": 99999, "auto_per_day": 0, "owner_max_count": 50,
                                     "warmup_sec": "много", "jpeg_quality": True,
                                     "device": " /dev/video2 ", "owner_interval_sec": 2}))
            cfg = core.load_config(p)
            self.assertEqual(cfg["keep_sec"], 600)
            self.assertEqual(cfg["auto_per_day"], 1)
            self.assertEqual(cfg["owner_max_count"], 5)
            self.assertEqual(cfg["warmup_sec"], 1.0)
            self.assertEqual(cfg["jpeg_quality"], 85)
            self.assertEqual(cfg["device"], "/dev/video2")
            self.assertEqual(cfg["owner_interval_sec"], 2.0)
            p.write_text("[1, 2")
            self.assertEqual(core.load_config(p), core.DEFAULTS)

    def test_shipped_config_is_default(self):
        self.assertEqual(core.load_config(core.CONFIG_FILE), core.DEFAULTS)

    def test_words(self):
        self.assertEqual([core.frames_word(n) for n in (1, 2, 5, 11, 21)],
                         ["1 кадр", "2 кадра", "5 кадров", "11 кадров", "21 кадр"])
        self.assertEqual(core.duration(200), "3 мин 20 с")
        self.assertEqual(core.duration(300), "5 мин")
        self.assertEqual(core.duration(42), "42 с")
        self.assertEqual(core.duration(0.3), "1 с")
        self.assertEqual(core.duration(239.99), "4 мин")


class LimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = fakes.Clock(DAY1)
        self.lim = core.Limits(dict(core.DEFAULTS), Path(self.tmp.name), self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_interval(self):
        self.assertIsNone(self.lim.reserve("auto"))
        self.clock.t += 100
        refusal = self.lim.reserve("auto")
        self.assertIn("не чаще раза в 5 мин", refusal)
        self.assertIn("через 3 мин 20 с", refusal)
        self.clock.t += 200
        self.assertIsNone(self.lim.reserve("auto"))

    def test_auto_per_day_and_next_day(self):
        for _ in range(30):
            self.assertIsNone(self.lim.reserve("auto"))
            self.clock.t += 300
        self.assertEqual(self.lim.info()["auto_left"], 0)
        self.assertIn("сегодня уже было 30", self.lim.reserve("auto"))
        self.clock.t = DAY2
        self.assertEqual(self.lim.info()["auto_left"], 30)
        self.assertIsNone(self.lim.reserve("auto"))

    def test_owner_per_hour_independent_of_auto(self):
        self.assertIsNone(self.lim.reserve("auto"))
        for _ in range(30):
            self.assertIsNone(self.lim.reserve("owner"))      # owner — без интервала
            self.clock.t += 10
        self.assertIn("зацикливание", self.lim.reserve("owner"))
        info = self.lim.info()
        self.assertEqual((info["auto_left"], info["owner_hour"]), (29, 30))
        self.clock.t += 3600
        self.assertIsNone(self.lim.reserve("owner"))

    def test_clock_went_back(self):
        self.assertIsNone(self.lim.reserve("auto"))
        self.clock.t -= 50                                   # NTP поправил часы назад
        self.assertIsNotNone(self.lim.reserve("auto"))
        self.clock.t -= 4000
        self.assertIsNone(self.lim.reserve("auto"))

    def test_corrupt_state(self):
        Path(self.tmp.name, "limits.json").write_text('{"auto": ["x", true, 5], "owner": 3}')
        self.assertIsNone(self.lim.reserve("auto"))


class SnapBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state, self.frames_dir = root / "state", root / "tmp"
        self.clock = fakes.Clock(DAY1)
        self.world = fakes.World()
        self.timers = []
        self.holders = ["zoom"]
        self.snap = self.make()

    def make(self, **cfg):
        conf = dict(core.DEFAULTS, **cfg)
        return core.Snapshotter(
            conf, state_dir=self.state, frames_dir=self.frames_dir, clock=self.clock,
            opener=self.world.opener, nodes=lambda: ["/dev/video0"], validate=lambda p: True,
            mono=self.world.clock, timer=lambda delay, fn: self.timers.append((delay, fn)) or Timer(),
            holders=lambda path: list(self.holders), sysfs=Path(self.tmp.name, "nosys"))

    def tearDown(self):
        self.tmp.cleanup()

    def journal(self) -> list[str]:
        p = self.state / "journal.log"
        return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

    def files(self) -> list[str]:
        return sorted(p.name for p in self.frames_dir.iterdir()) if self.frames_dir.exists() else []


class Timer:
    cancelled = False

    def cancel(self):
        self.cancelled = True


class SnapshotTest(SnapBase):
    def test_auto_one_small_frame(self):
        ok, text = self.snap.snapshot("auto")
        self.assertTrue(ok, text)
        self.assertEqual(self.files(), ["snap-1.jpg"])
        path = self.frames_dir / "snap-1.jpg"
        self.assertIn(str(path), text)
        self.assertIn("осталось: 29", text)
        with Image.open(path) as img:
            self.assertEqual(max(img.size), 640)
            self.assertEqual(img.size, (640, 360))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.frames_dir.stat().st_mode), 0o700)
        self.assertEqual(self.world.open_handles, 0)
        self.assertEqual(self.world.stream_calls, [True, False])
        # таймер удаления — через 10 минут
        self.assertEqual(len(self.timers), 1)
        self.assertAlmostEqual(self.timers[0][0], 600.5, delta=0.01)

    def test_journal_has_only_time_reason_result(self):
        self.snap.snapshot("auto")
        self.snap.snapshot("auto")                      # отказ по интервалу
        self.world.busy = True
        self.snap.snapshot("owner", 2)
        lines = self.journal()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (auto|owner) [a-z]+$")
        self.assertEqual([l.split()[-1] for l in lines], ["ok", "limit", "busy"])

    def test_owner_several_large_frames(self):
        ok, text = self.snap.snapshot("owner", 3)
        self.assertTrue(ok, text)
        self.assertEqual(self.files(), ["snap-1.jpg", "snap-2.jpg", "snap-3.jpg"])
        self.assertIn("Снято 3 кадра", text)
        with Image.open(self.frames_dir / "snap-3.jpg") as img:
            self.assertEqual(img.size, (1280, 720))
        self.assertNotIn("осталось", text)

    def test_count_rules(self):
        ok, text = self.snap.snapshot("owner", 9)
        self.assertTrue(ok)
        self.assertIn("прижат к 5", text)
        self.assertEqual(len(self.files()), 5)
        ok, text = self.snap.snapshot("auto", 3)
        self.assertTrue(ok)
        self.assertIn("ровно один кадр", text)
        self.assertEqual(self.files(), ["snap-1.jpg"])      # прежние кадры перезаписаны
        ok, text = self.snap.snapshot("owner", "2")
        self.assertTrue(ok, text)
        for bad in (1.5, "два", True, [1]):
            ok, text = self.snap.snapshot("owner", bad)
            self.assertFalse(ok, bad)

    def test_bad_reason_touches_nothing(self):
        for reason in (None, "", "AUTO", "хозяин"):
            ok, text = self.snap.snapshot(reason)
            self.assertFalse(ok)
        self.assertEqual(self.world.opened, [])
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.snap.limits.info()["auto_left"], 30)

    def test_auto_limits_through_snapshot(self):
        self.assertTrue(self.snap.snapshot("auto")[0])
        opened = len(self.world.opened)
        ok, text = self.snap.snapshot("auto")
        self.assertFalse(ok)
        self.assertIn("Отказ", text)
        self.assertEqual(len(self.world.opened), opened)      # камеру не открывали
        self.assertTrue(self.snap.snapshot("owner")[0])       # owner не ограничен интервалом

    def test_busy_camera(self):
        self.assertTrue(self.snap.snapshot("owner")[0])
        before = (self.frames_dir / "snap-1.jpg").read_bytes()
        self.world.busy = True
        ok, text = self.snap.snapshot("auto")
        self.assertFalse(ok)
        self.assertIn("занята другой программой", text)
        self.assertIn("zoom", text)
        self.assertIn("ничего не трогала", text)
        self.assertEqual(self.world.stream_calls, [True, False])     # только наш первый снимок
        self.assertEqual((self.frames_dir / "snap-1.jpg").read_bytes(), before)
        self.assertEqual(self.world.open_handles, 0)

    def test_no_camera(self):
        snap = core.Snapshotter(dict(core.DEFAULTS), state_dir=self.state,
                                frames_dir=self.frames_dir, clock=self.clock,
                                opener=self.world.opener, nodes=lambda: [], timer=lambda d, f: Timer())
        ok, text = snap.snapshot("auto")
        self.assertFalse(ok)
        self.assertIn("не найдена", text)
        self.assertEqual(self.journal()[-1].split()[-1], "missing")
        ok, text = snap.status()
        self.assertIn("Камера: нет", text)

    def test_dark_frame(self):
        self.world.source = iter([(fakes.jpeg(1280, 720, (3, 3, 3)), 0)] * 100)
        ok, text = self.snap.snapshot("auto")
        self.assertTrue(ok)
        self.assertIn("почти чёрный", text)

    def test_camera_lock(self):
        with core.flocked(self.state / "camera.lock"):
            ok, text = self.snap.snapshot("owner")
            self.assertFalse(ok)
            self.assertIn("уже снимает", text)
            self.assertIn("сейчас снимает", self.snap.status()[1])
        self.assertEqual(self.world.opened, [])
        self.assertEqual(self.snap.limits.info()["owner_hour"], 0)

    def test_unexpected_error(self):
        def broken(data, fmt):
            raise RuntimeError("boom")
        self.world.formats = [v4l2.MJPG]
        import imaging
        orig = imaging.convert
        imaging.convert = broken
        try:
            ok, text = self.snap.snapshot("auto")
        finally:
            imaging.convert = orig
        self.assertFalse(ok)
        self.assertEqual(self.world.open_handles, 0)


class Lifetime(SnapBase):
    def test_expire_after_keep(self):
        self.snap.snapshot("owner", 2)
        delay, fire = self.timers[-1]
        self.clock.t += 300
        fire()                                        # рано: таймер сработал раньше времени
        self.assertEqual(len(self.files()), 2)
        self.assertGreaterEqual(self.timers[-1][0], 30)
        self.clock.t += 300
        self.timers[-1][1]()
        self.assertEqual(self.files(), [])

    def test_cleanup_on_every_call_and_start(self):
        self.snap.snapshot("auto")
        self.clock.t += 601
        self.snap.status()
        self.assertEqual(self.files(), [])
        self.snap.snapshot("owner")
        Path(self.frames_dir, "snap-9.jpg.tmp").write_bytes(b"x")
        Path(self.frames_dir, "keep-me.txt").write_bytes(b"x")
        self.clock.t += 100
        fresh = self.make()
        fresh.startup()
        self.assertEqual(self.files(), ["keep-me.txt", "snap-1.jpg"])
        self.assertAlmostEqual(self.timers[-1][0], 500.5, delta=0.01)
        self.clock.t += 600
        fresh.startup()
        self.assertEqual(self.files(), ["keep-me.txt"])

    def test_clear_and_shutdown(self):
        self.snap.snapshot("owner", 3)
        ok, text = self.snap.clear()
        self.assertTrue(ok)
        self.assertIn("Удалено: 3 кадра", text)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.snap.clear()[1], "Кадров не было.")
        self.snap.snapshot("owner")
        self.snap.shutdown()
        self.assertEqual(self.files(), [])


class Status(SnapBase):
    def test_free(self):
        self.snap.snapshot("auto")
        self.clock.t += 60
        ok, text = self.snap.status()
        self.assertTrue(ok)
        self.assertIn("Камера: /dev/video0", text)
        self.assertIn("свободна", text)
        self.assertIn("осталось 29 из 30", text)
        self.assertIn("через 4 мин", text)
        self.assertIn("за последний час 0 из 30", text)
        self.assertIn("удалятся через 9 мин", text)
        self.assertEqual(self.world.stream_calls, [True, False])      # статус поток не включал

    def test_busy(self):
        self.world.busy = True
        ok, text = self.snap.status()
        self.assertIn("занята другой программой (zoom)", text)
        self.assertIn("можно сейчас", text)
        self.assertIn("Кадров сейчас нет", text)
        self.assertEqual(self.world.stream_calls, [])
        self.assertEqual(self.world.open_handles, 0)

    def test_denied(self):
        self.snap = self.make(device="/dev/video0")
        self.world.open_errors["/dev/video0"] = errno.EACCES
        self.assertIn("Нет доступа", self.snap.status()[1])


if __name__ == "__main__":
    unittest.main()
