"""Снимок: лимит частоты, отказ во время записи, сетка, чёрный кадр, секреты, удаление старых."""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

import snapshot
from geometry import Monitor
from snapshot import RateLimit, Snapshotter, draw_grid, is_black, parse_tsv, secret_boxes, sweep

MON = Monitor("DP-2", 1080, 0, 1920, 1080, 1.0, True)


def colorful(w=1920, h=1080):
    img = Image.new("RGB", (w, h), (40, 60, 90))
    d = ImageDraw.Draw(img)
    for i in range(0, w, 160):
        d.rectangle([i, 0, i + 80, h], fill=(200, 180, 40))
    return img


TSV_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def tsv(words):
    rows = [TSV_HEADER]
    for i, (line, x, y, w, h, text) in enumerate(words):
        rows.append(f"5\t1\t1\t1\t{line}\t{i}\t{x}\t{y}\t{w}\t{h}\t90\t{text}")
    return "\n".join(rows) + "\n"


class Run:
    """Подмена subprocess.run: grim пишет картинку, tesseract отдаёт TSV."""

    def __init__(self, img=None, window_img=None, tsv_text="", grim_rc=0, on_grim=None):
        self.img = img if img is not None else colorful()
        self.window_img = window_img
        self.tsv = tsv_text
        self.grim_rc = grim_rc
        self.on_grim = on_grim
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if "grim" in cmd:
            out = Path(cmd[-1])
            if self.grim_rc == 0:
                img = self.window_img if "-T" in cmd else self.img
                img.save(out, "PNG")
            if self.on_grim:
                self.on_grim()
            return subprocess.CompletedProcess(cmd, self.grim_rc, "", "" if self.grim_rc == 0 else "no output")
        if "--list-langs" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "List of languages:\neng\nrus\nosd\n", "")
        if "tesseract" in cmd:
            return subprocess.CompletedProcess(cmd, 0, self.tsv, "")
        raise AssertionError(cmd)

    def count(self, prog):
        return sum(1 for c in self.calls if prog in c and "--list-langs" not in c)


class Base(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.TemporaryDirectory()
        self.root = Path(self._d.name)
        self.tmp = self.root / "tmp"
        self.state = self.root / "state"
        self.now = 1_000_000.0
        self.rec = {"on": False}

    def tearDown(self):
        self._d.cleanup()

    def snap(self, run=None, which=lambda p: "/usr/bin/" + p, toplevels=None):
        self.run = run or Run()
        return Snapshotter(tmp_dir=self.tmp, state_dir=self.state, run=self.run, which=which,
                           clock=lambda: self.now, recording=lambda: self.rec["on"],
                           toplevels=toplevels, timers=False)

    def files(self):
        return sorted(p.name for p in self.tmp.iterdir()) if self.tmp.exists() else []


class TestRateLimit(Base):
    def test_once_per_10s(self):
        lim = RateLimit(self.state / "limit.json", clock=lambda: self.now)
        self.assertTrue(lim.reserve()[0])
        ok, _prev, left = lim.reserve()
        self.assertFalse(ok)
        self.assertAlmostEqual(left, 10)
        self.now += 9.5
        self.assertFalse(lim.reserve()[0])
        self.now += 0.6
        self.assertTrue(lim.reserve()[0])

    def test_cannot_lower_and_rollback(self):
        lim = RateLimit(self.state / "limit.json", interval=1, clock=lambda: self.now)
        self.assertEqual(lim.interval, 10)
        ok, prev, _ = lim.reserve()
        lim.rollback(prev)
        self.assertTrue(lim.reserve()[0])

    def test_clock_back(self):
        lim = RateLimit(self.state / "limit.json", clock=lambda: self.now)
        lim.reserve()
        self.now -= 3600                       # часы ушли назад — не блокировать на час
        ok, _, left = lim.reserve()
        self.assertFalse(ok)
        self.assertLessEqual(left, 10)
        self.now += 10
        self.assertTrue(lim.reserve()[0])

    def test_shared_between_processes(self):
        a = RateLimit(self.state / "limit.json", clock=lambda: self.now)
        b = RateLimit(self.state / "limit.json", clock=lambda: self.now)
        self.assertTrue(a.reserve()[0])
        self.assertFalse(b.reserve()[0])


class TestTake(Base):
    def test_snapshot_with_grid(self):
        s = self.snap()
        res = s.take(MON)
        self.assertTrue(res["ok"], res["text"])
        p = Path(res["path"])
        self.assertTrue(p.exists())
        self.assertEqual(p.parent, self.tmp)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.files(), [p.name])            # сырой кадр удалён
        with Image.open(p) as im:
            self.assertEqual(im.size, (1920, 1080))
            # линия сетки на x=80 темнее/светлее фона, а не исходный цвет
            self.assertNotEqual(im.getpixel((80, 500)), (200, 180, 40))
        self.assertIn("1920×1080", res["text"])
        self.assertIn("A–X", res["text"])
        self.assertIn("1–14", res["text"])
        self.assertIn("Read", res["text"])
        meta = s.load_meta()
        self.assertEqual((meta["img_w"], meta["img_h"], meta["cell"]), (1920, 1080, 80))
        self.assertEqual(meta["monitor"]["name"], "DP-2")
        # grim и tesseract — с nice 19
        for c in self.run.calls:
            if "grim" in c or ("tesseract" in c and "--list-langs" not in c):
                self.assertEqual(c[:3], ["nice", "-n", "19"])

    def test_no_grid(self):
        s = self.snap()
        res = s.take(MON, grid=False)
        with Image.open(res["path"]) as im:
            self.assertEqual(im.getpixel((80, 500)), (200, 180, 40))
        self.assertIn("Сетка не нарисована", res["text"])

    def test_custom_cell(self):
        res = self.snap().take(MON, cell=120)
        self.assertIn("120×120", res["text"])

    def test_rate_limit(self):
        s = self.snap()
        self.assertTrue(s.take(MON)["ok"])
        self.now += 3
        res = s.take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("10 с", res["text"])
        self.assertEqual(self.run.count("grim"), 1)
        self.assertGreater(s.wait_left(), 6)
        self.now += 7
        self.assertTrue(s.take(MON)["ok"])

    def test_refuses_during_recording(self):
        self.rec["on"] = True
        s = self.snap()
        res = s.take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("запись", res["text"])
        self.assertEqual(self.run.count("grim"), 0)
        self.rec["on"] = False
        self.assertTrue(s.take(MON)["ok"])           # лимит не потрачен

    def test_recording_started_during_grab(self):
        run = Run(on_grim=lambda: self.rec.update(on=True))
        res = self.snap(run).take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("запись", res["text"])
        self.assertEqual(self.files(), [])           # снимок удалён

    def test_grim_failure_does_not_spend_limit(self):
        s = self.snap(Run(grim_rc=1))
        res = s.take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("no output", res["text"])
        self.assertEqual(s.wait_left(), 0)
        self.assertEqual(self.files(), [])

    def test_no_grim(self):
        res = self.snap(which=lambda p: None).take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("grim", res["text"])

    def test_previous_snapshots_removed(self):
        s = self.snap()
        first = s.take(MON)["path"]
        self.now += 11
        second = s.take(MON)["path"]
        self.assertFalse(Path(first).exists())
        self.assertTrue(Path(second).exists())
        self.assertEqual(self.files(), [Path(second).name])

    def test_expire_and_cleanup(self):
        s = self.snap()
        p = s.take(MON)["path"]
        s._expire(Path(p))                           # таймер на 2 минуты сработал
        self.assertFalse(Path(p).exists())
        self.now += 11
        p2 = s.take(MON)["path"]
        s.cleanup()                                  # выход процесса
        self.assertFalse(Path(p2).exists())

    def test_timer_deletes_after_keep(self):
        s = Snapshotter(tmp_dir=self.tmp, state_dir=self.state, run=Run(),
                        which=lambda p: "/x", clock=lambda: self.now,
                        recording=lambda: False, keep_sec=0.05)
        p = Path(s.take(MON)["path"])
        for _ in range(100):
            if not p.exists():
                break
            time.sleep(0.02)
        self.assertFalse(p.exists())

    def test_failed_save_leaves_nothing(self):
        from unittest import mock
        with mock.patch.object(snapshot.os, "fdopen", side_effect=OSError("нет места")):
            res = self.snap().take(MON)
        self.assertFalse(res["ok"])
        self.assertIn("нет места", res["text"])
        self.assertEqual(self.files(), [])

    def test_big_snapshot_downscaled(self):
        mon = Monitor("DP-2", 0, 0, 1920, 1080, 2.0, True)
        res = self.snap(Run(img=colorful(3840, 2160))).take(mon)
        meta = res["meta"]
        self.assertEqual((meta["img_w"], meta["img_h"]), (2560, 1440))
        self.assertIn("масштаб 2", res["text"])


class TestBlack(Base):
    def test_is_black(self):
        self.assertTrue(is_black(Image.new("RGB", (1920, 1080))))
        dark = Image.new("RGB", (1920, 1080), (5, 5, 5))
        self.assertTrue(is_black(dark))
        self.assertFalse(is_black(colorful()))
        dim = Image.new("RGB", (1920, 1080), (8, 8, 8))
        ImageDraw.Draw(dim).text((100, 100), "MENU", fill=(220, 220, 220))
        ImageDraw.Draw(dim).rectangle([600, 400, 900, 600], fill=(120, 30, 30))
        self.assertFalse(is_black(dim))              # тёмная сцена с интерфейсом — не «чёрный кадр»

    def test_black_warns(self):
        res = self.snap(Run(img=Image.new("RGB", (1920, 1080)))).take(MON)
        self.assertTrue(res["ok"])
        self.assertIn("чёрный", res["text"])

    def test_black_falls_back_to_window_capture(self):
        mon = Monitor("DP-2", 1080, 0, 1920, 1080, 1.0, True, True, "steam_app_2536520", "Diablo II")
        run = Run(img=Image.new("RGB", (1920, 1080)), window_img=colorful())
        tops = [{"identifier": "abc123", "app_id": "steam_app_2536520", "title": "Diablo II"}]
        res = self.snap(run, toplevels=lambda: tops).take(mon)
        self.assertTrue(res["ok"])
        self.assertTrue(any("-T" in c and "abc123" in c for c in run.calls))
        self.assertIn("окно", res["text"])
        self.assertEqual(res["meta"]["source"], "окно")
        saved = (self.state / "last.json").read_text()
        self.assertNotIn("Diablo", saved)               # заголовок окна на диск не попал
        with Image.open(res["path"]) as im:
            self.assertFalse(is_black(im))
        self.assertEqual(self.files(), [Path(res["path"]).name])

    def test_window_fallback_only_for_fullscreen(self):
        run = Run(img=Image.new("RGB", (1920, 1080)), window_img=colorful())
        res = self.snap(run, toplevels=lambda: [{"identifier": "x", "app_id": "", "title": ""}]).take(MON)
        self.assertFalse(any("-T" in c for c in run.calls))
        self.assertIn("чёрный", res["text"])


class TestSecrets(Base):
    def test_parse_and_find(self):
        text = tsv([(1, 10, 10, 90, 20, "password:"), (1, 110, 10, 120, 20, "hunter2xyz"),
                    (2, 10, 50, 60, 20, "Привет"), (2, 80, 50, 60, 20, "мир"),
                    (3, 10, 90, 400, 20, "ghp_" + "sample" * 5)])
        lines = parse_tsv(text)
        self.assertEqual(len(lines), 3)
        boxes = secret_boxes(lines)
        self.assertIn((110, 10, 120, 20), boxes)
        self.assertIn((10, 90, 400, 20), boxes)
        self.assertNotIn((10, 50, 60, 20), boxes)
        self.assertNotIn((10, 10, 90, 20), boxes)    # саму надпись «password:» не трогаем

    def test_parse_ignores_junk(self):
        self.assertEqual(parse_tsv(""), [])
        self.assertEqual(parse_tsv(TSV_HEADER + "\n4\t1\t1\t1\t1\t0\t0\t0\t9\t9\t-1\t\n5\tx\n"), [])

    def test_redacted_in_saved_copy_and_warned(self):
        img = Image.new("RGB", (1920, 1080), (250, 250, 250))
        run = Run(img=img, tsv_text=tsv([(1, 400, 300, 90, 20, "token="),
                                          (1, 500, 300, 300, 24, "sk-ant-" + "example123" * 3)]))
        res = self.snap(run).take(MON, grid=False)
        self.assertTrue(res["ok"])
        self.assertIn("⚠", res["text"])
        self.assertIn("замазаны", res["text"])
        self.assertIn("I4", res["text"])             # клетка, где был секрет (650, 312)
        with Image.open(res["path"]) as im:
            r, g, b = im.getpixel((520, 302))       # в стороне от красной диагонали-пометки
            self.assertLess(max(r, g, b), 60)        # замазано тёмным
            self.assertEqual(im.getpixel((100, 100)), (250, 250, 250))

    def test_no_tesseract(self):
        res = self.snap(which=lambda p: None if p == "tesseract" else "/x").take(MON)
        self.assertTrue(res["ok"])
        self.assertIn("не удалось", res["text"])

    def test_clean_screen_no_warning(self):
        res = self.snap(Run(tsv_text=tsv([(1, 1, 1, 50, 20, "Инвентарь")]))).take(MON)
        self.assertNotIn("⚠", res["text"])


class TestSweep(Base):
    def test_sweep(self):
        self.tmp.mkdir()
        old = self.tmp / "snap-old.png"
        new = self.tmp / "snap-new.png"
        raw = self.tmp / "raw-x.png"
        other = self.tmp / "notes.txt"
        for f in (old, new, raw, other):
            f.write_text("x")
        os.utime(old, (self.now - 500, self.now - 500))
        os.utime(raw, (self.now - 500, self.now - 500))
        os.utime(new, (self.now - 5, self.now - 5))
        self.assertEqual(sweep(self.tmp, 120, now=self.now), 2)
        self.assertEqual(self.files(), ["notes.txt", "snap-new.png"])
        self.assertEqual(sweep(self.tmp, 0, now=self.now, keep={new}), 0)
        self.assertEqual(sweep(self.tmp, 0, now=self.now), 1)
        self.assertEqual(sweep(self.root / "nope", 0), 0)


class TestGrid(unittest.TestCase):
    def test_labels_drawn(self):
        from geometry import Grid
        img = Image.new("RGB", (400, 300), (255, 255, 255))
        out = draw_grid(img, Grid(400, 300, 100))
        self.assertEqual(out.size, (400, 300))
        # в левом верхнем углу клетки — тёмная подложка подписи
        self.assertLess(sum(out.getpixel((4, 4))), 600)
        self.assertEqual(out.getpixel((60, 60)), (255, 255, 255))   # середина клетки чистая


if __name__ == "__main__":
    unittest.main()
