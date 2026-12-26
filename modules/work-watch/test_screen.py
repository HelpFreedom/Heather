import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import screen
from screen import MIN_INTERVAL, ScreenReader, is_recording, sweep_tmp


class FakeClock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRun:
    """Подмена subprocess.run: grim пишет файл, tesseract «распознаёт» текст."""

    def __init__(self, ocr="Привет\n\n\npassword: hunter2xyz\nконец", grim_ok=True, on_grim=None):
        self.calls = []
        self.ocr = ocr
        self.grim_ok = grim_ok
        self.on_grim = on_grim
        self.seen_shot_exists = None

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if "grim" in cmd:
            if self.grim_ok:
                Path(cmd[-1]).write_bytes(b"\x89PNG fake")
            if self.on_grim:
                self.on_grim()
            return subprocess.CompletedProcess(cmd, 0 if self.grim_ok else 1, "", "grim: ошибка")
        if cmd[:2] == ["tesseract", "--list-langs"]:
            return subprocess.CompletedProcess(cmd, 0, "List of languages:\neng\nosd\nrus\n", "")
        if "tesseract" in cmd:
            shot = Path(cmd[cmd.index("tesseract") + 1])
            self.seen_shot_exists = shot.exists()
            self.langs = cmd[cmd.index("-l") + 1]
            self.env = kw.get("env")
            return subprocess.CompletedProcess(cmd, 0, self.ocr, "")
        raise AssertionError(cmd)

    def count(self, prog):
        return sum(1 for c in self.calls if prog in c and "--list-langs" not in c)


def which_all(name):
    return f"/usr/bin/{name}"


class Base(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.d = Path(self._d.name)
        self.tmp = self.d / "tmp"
        self.limit = self.d / "state" / "screen.json"
        self.clock = FakeClock()
        self.recording = False

    def tearDown(self):
        self._d.cleanup()

    def reader(self, run, which=which_all, **kw):
        return ScreenReader(tmp_dir=self.tmp, limit_file=self.limit, run=run, which=which,
                            clock=self.clock, recording=lambda: self.recording, **kw)

    def shots(self):
        return list(self.tmp.glob("shot-*")) if self.tmp.exists() else []


class ScreenTest(Base):
    def test_ocr_masks_and_deletes_shot(self):
        run = FakeRun()
        ok, text = self.reader(run).read("DP-2")
        self.assertTrue(ok, text)
        self.assertIn("Привет", text)
        self.assertNotIn("hunter2xyz", text)
        self.assertIn("[скрыто]", text)
        self.assertNotIn("\n\n\n", text)
        self.assertTrue(run.seen_shot_exists)
        self.assertEqual(self.shots(), [])               # снимок удалён сразу
        self.assertEqual(run.langs, "rus+eng")
        self.assertEqual(run.env.get("OMP_THREAD_LIMIT"), "1")
        grim = next(c for c in run.calls if "grim" in c)
        self.assertEqual(grim[:3], ["nice", "-n", "19"])
        self.assertEqual(grim[grim.index("-o") + 1], "DP-2")
        # распознанный текст никуда не записан
        for f in self.d.rglob("*"):
            if f.is_file():
                self.assertNotIn("Привет", f.read_text("utf-8", "replace"))

    def test_rate_limit_hard(self):
        run = FakeRun()
        r = self.reader(run)
        self.assertTrue(r.read("DP-2")[0])
        self.clock.t += 10 * 60
        ok, text = r.read("DP-2")
        self.assertFalse(ok)
        self.assertIn("через 20 мин", text)
        self.assertEqual(run.count("grim"), 1)
        # другой процесс (новый экземпляр) видит тот же лимит
        ok, _ = self.reader(run).read("DP-2")
        self.assertFalse(ok)
        self.assertGreater(r.wait_left(), 0)
        self.clock.t += 20 * 60
        self.assertEqual(r.wait_left(), 0)
        self.assertTrue(r.read("DP-2")[0])
        self.assertEqual(run.count("grim"), 2)

    def test_limit_cannot_be_lowered(self):
        r = self.reader(FakeRun(), min_interval=60)
        self.assertEqual(r.min_interval, MIN_INTERVAL)

    def test_clock_back_does_not_unlock(self):
        run = FakeRun()
        r = self.reader(run)
        self.assertTrue(r.read("DP-2")[0])
        self.clock.t -= 3600                              # часы ушли назад
        self.assertFalse(r.read("DP-2")[0])
        self.clock.t += MIN_INTERVAL
        self.assertTrue(r.read("DP-2")[0])

    def test_grim_failure_does_not_spend_limit(self):
        r = self.reader(FakeRun(grim_ok=False))
        ok, text = r.read("DP-2")
        self.assertFalse(ok)
        self.assertIn("не получился", text)
        self.assertEqual(self.shots(), [])
        run = FakeRun()
        self.assertTrue(self.reader(run).read("DP-2")[0])

    def test_no_work_while_recording(self):
        self.recording = True
        run = FakeRun()
        ok, text = self.reader(run).read("DP-2")
        self.assertFalse(ok)
        self.assertIn("запись экрана", text)
        self.assertEqual(run.calls, [])                   # ни grim, ни tesseract
        self.assertFalse(self.limit.exists())             # лимит не потрачен
        self.recording = False
        self.assertTrue(self.reader(run).read("DP-2")[0])

    def test_recording_started_during_capture(self):
        def start():
            self.recording = True
        run = FakeRun(on_grim=start)
        ok, text = self.reader(run).read("DP-2")
        self.assertFalse(ok)
        self.assertEqual(run.count("tesseract"), 0)
        self.assertEqual(self.shots(), [])

    def test_bad_monitor_name(self):
        run = FakeRun()
        ok, _ = self.reader(run).read("DP-2; rm -rf ~")
        self.assertFalse(ok)
        self.assertEqual(run.calls, [])

    def test_without_tesseract_returns_path_then_deletes(self):
        run = FakeRun()

        def which(name):
            return None if name == "tesseract" else f"/usr/bin/{name}"
        r = self.reader(run, which=which, read_grace=0.2)
        ok, text = r.read("DP-2")
        self.assertTrue(ok)
        shots = self.shots()
        self.assertEqual(len(shots), 1)
        self.assertIn(str(shots[0]), text)
        self.assertEqual(shots[0].stat().st_mode & 0o777, 0o600)
        deadline = time.time() + 5
        while self.shots() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.shots(), [])

    def test_sweep_tmp(self):
        self.tmp.mkdir(parents=True)
        old = self.tmp / "shot-old.png"
        new = self.tmp / "shot-new.png"
        other = self.tmp / "keep.txt"
        for f in (old, new, other):
            f.write_bytes(b"x")
        os.utime(old, (time.time() - 600, time.time() - 600))
        self.assertEqual(sweep_tmp(self.tmp), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists() and other.exists())


class RecordingDetectTest(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.d = Path(self._d.name)
        self.proc = self.d / "proc"
        self.run_dir = self.d / "run"
        self.proc.mkdir()
        self.run_dir.mkdir()

    def tearDown(self):
        self._d.cleanup()

    def add_proc(self, pid, comm):
        p = self.proc / str(pid)
        p.mkdir()
        (p / "comm").write_text(comm + "\n")

    def test_none(self):
        self.add_proc(10, "kitty")
        (self.proc / "self").mkdir()
        self.assertFalse(is_recording(str(self.run_dir), str(self.proc)))

    def test_pidfile(self):
        self.add_proc(42, "wf-recorder")
        (self.run_dir / "screenrec.pid").write_text("42\n")
        self.assertTrue(is_recording(str(self.run_dir), str(self.proc)))

    def test_stale_pidfile(self):
        self.add_proc(42, "bash")
        (self.run_dir / "screenrec.pid").write_text("42\n")
        self.assertFalse(is_recording(str(self.run_dir), str(self.proc)))

    def test_scan_proc(self):
        self.add_proc(7, "zsh")
        self.add_proc(99, "wf-recorder")
        self.assertTrue(is_recording(str(self.run_dir), str(self.proc)))


class CleanTest(unittest.TestCase):
    def test_clean_ocr(self):
        self.assertEqual(screen.clean_ocr("\n\na  \n\n\n\nb\f"), "a\n\nb")


if __name__ == "__main__":
    unittest.main()
