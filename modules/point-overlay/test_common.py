"""Общее: запись экрана, цвета, похожее на секреты; клиент оверлея; разбор мониторов."""

import json
import tempfile
import unittest
from pathlib import Path

import common
from client import OverlayClient, request
from common import clean_text, is_recording, parse_color, secret_spans, wal_color
from wayland_info import find_toplevel, parse_wlr_randr


def fake_proc(root: Path, procs: dict) -> str:
    for pid, comm in procs.items():
        (root / str(pid)).mkdir(parents=True)
        (root / str(pid) / "comm").write_text(comm + "\n")
    (root / "self").mkdir()
    return str(root)


class TestRecording(unittest.TestCase):
    def test_detects_recorder_process(self):
        with tempfile.TemporaryDirectory() as d:
            proc = fake_proc(Path(d) / "proc", {1: "systemd", 200: "wf-recorder"})
            self.assertTrue(is_recording(runtime_dir=d, proc=proc))

    def test_no_recorder(self):
        with tempfile.TemporaryDirectory() as d:
            proc = fake_proc(Path(d) / "proc", {1: "systemd", 300: "mpv"})
            self.assertFalse(is_recording(runtime_dir=d, proc=proc))

    def test_pid_file(self):
        with tempfile.TemporaryDirectory() as d:
            proc = fake_proc(Path(d) / "proc", {1: "systemd", 42: "wf-recorder"})
            (Path(d) / "screenrec.pid").write_text("42\n")
            self.assertTrue(is_recording(runtime_dir=d, proc=proc))
            (Path(d) / "screenrec.pid").write_text("999\n")      # устаревший pid-файл
            # процесс 42 всё ещё есть в /proc — запись идёт
            self.assertTrue(is_recording(runtime_dir=d, proc=proc))

    def test_stale_pid_file_without_recorder(self):
        with tempfile.TemporaryDirectory() as d:
            proc = fake_proc(Path(d) / "proc", {1: "systemd"})
            (Path(d) / "screenrec.pid").write_text("1\n")
            self.assertFalse(is_recording(runtime_dir=d, proc=proc))
            self.assertFalse(is_recording(runtime_dir=d, proc=str(Path(d) / "nope")))


class TestColors(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_color("#ff0000"), (1.0, 0.0, 0.0))
        self.assertEqual(parse_color("00FF00"), (0.0, 1.0, 0.0))
        self.assertEqual(parse_color("Red"), parse_color(common.NAMED["red"]))
        self.assertEqual(parse_color("жёлтый"), parse_color("yellow"))
        for bad in (None, 5, "", "#fff", "#gggggg", "rgb(1,2,3)"):
            self.assertIsNone(parse_color(bad))

    def write(self, d, colors):
        p = Path(d) / "colors.json"
        p.write_text(json.dumps({"colors": colors}))
        return p

    def test_wal_vivid(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, {"color0": "#1b131b", "color1": "#9D565C", "color2": "#E2695E",
                               "color4": "#6A738C", "color7": "#f1dcd2"})
            r, g, b = wal_color(p)
            self.assertEqual(r, 1.0)              # самый яркий (#E2695E), чуть подтянут
            self.assertGreater(r - b, 0.4)

    def test_wal_dull_or_missing(self):
        fallback = parse_color(common.FALLBACK_COLOR)
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, {"color1": "#777777", "color2": "#808890"})
            self.assertEqual(wal_color(p), fallback)
            self.assertEqual(wal_color(Path(d) / "нет.json"), fallback)
            bad = Path(d) / "bad.json"
            bad.write_text("[1, 2")
            self.assertEqual(wal_color(bad), fallback)


class TestText(unittest.TestCase):
    def test_clean_text(self):
        self.assertEqual(clean_text("  a\n\tb\x00c  ", 40), "a b c")
        self.assertEqual(clean_text(None, 10), "")
        self.assertEqual(len(clean_text("x" * 100, 40)), 40)

    def test_secret_spans(self):
        def found(text):
            return [text[a:b] for a, b in secret_spans(text)]
        self.assertEqual(found("password: hunter2xyz"), ["hunter2xyz"])
        self.assertEqual(found("пароль = Qwerty12345"), ["Qwerty12345"])
        self.assertEqual(found("export TOKEN=abc123def456"), ["abc123def456"])
        self.assertTrue(found("ghp_" + "sample" * 5))
        self.assertTrue(found("Authorization: Bearer abcdefghijklmnop.qrstu"))
        self.assertEqual(found("https://user:s3cr3t@example.com"), ["s3cr3t"])
        self.assertEqual(found("карта 4111 1111 1111 1111"), ["4111 1111 1111 1111"])
        self.assertTrue(found("-----BEGIN OPENSSH PRIVATE KEY-----"))
        self.assertTrue(found("код: 4821"))
        for clean in ("Инвентарь", "Health 120/120", "Нажми на кнопку Export",
                      "1234 5678 9012 3456", "Diablo II: Resurrected"):
            self.assertEqual(found(clean), [], clean)

    def test_boottime_monotonic(self):
        a = common.boottime()
        b = common.boottime()
        self.assertLessEqual(a, b)


class TestClient(unittest.TestCase):
    def test_running_overlay_no_spawn(self):
        spawned = []
        c = OverlayClient(request=lambda m: {"ok": True}, spawn=lambda: spawned.append(1))
        self.assertEqual(c.send({"op": "show"}, start=True), {"ok": True})
        self.assertEqual(spawned, [])

    def test_spawn_and_wait(self):
        state = {"up": False, "tries": 0}

        def req(m):
            state["tries"] += 1
            return {"ok": True} if state["up"] and state["tries"] > 3 else None

        def spawn():
            state["up"] = True

        t = {"now": 0.0}

        def sleep(s):
            t["now"] += s

        c = OverlayClient(request=req, spawn=spawn, sleep=sleep, clock=lambda: t["now"])
        self.assertEqual(c.send({"op": "show"}, start=True), {"ok": True})

    def test_no_start_when_not_asked(self):
        spawned = []
        c = OverlayClient(request=lambda m: None, spawn=lambda: spawned.append(1))
        self.assertIsNone(c.send({"op": "clear"}))
        self.assertFalse(c.running())
        self.assertEqual(spawned, [])

    def test_gives_up(self):
        t = {"now": 0.0}

        def sleep(s):
            t["now"] += s

        c = OverlayClient(request=lambda m: None, spawn=lambda: None, sleep=sleep,
                          clock=lambda: t["now"], start_wait=2)
        self.assertIsNone(c.send({"op": "show"}, start=True))

    def test_request_without_socket(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(request({"op": "ping"}, sock_path=Path(d) / "none.sock", timeout=1))


class TestMonitors(unittest.TestCase):
    RANDR = [
        {"name": "HDMI-A-2", "enabled": True, "position": {"x": 0, "y": 0}, "transform": "90",
         "scale": 1.0, "modes": [{"width": 1920, "height": 1080, "current": True}]},
        {"name": "DP-2", "enabled": True, "position": {"x": 1080, "y": 0}, "transform": "normal",
         "scale": 1.0, "modes": [{"width": 1920, "height": 1080, "current": False},
                                 {"width": 2560, "height": 1440, "current": True}]},
        {"name": "eDP-1", "enabled": True, "position": {"x": 3640, "y": 0}, "transform": "normal",
         "scale": 2.0, "modes": [{"width": 3840, "height": 2160, "current": True}]},
        {"name": "HDMI-A-1", "enabled": False, "modes": []},
    ]

    def test_parse_wlr_randr(self):
        mons = parse_wlr_randr(json.dumps(self.RANDR))
        self.assertEqual([m.name for m in mons], ["HDMI-A-2", "DP-2", "eDP-1"])
        self.assertEqual((mons[0].width, mons[0].height), (1080, 1920))     # повёрнут
        self.assertEqual((mons[1].width, mons[1].height), (2560, 1440))
        self.assertEqual((mons[2].width, mons[2].height, mons[2].scale), (1920, 1080, 2.0))
        self.assertEqual(mons[2].phys, (3840, 2160))

    def test_query_falls_back_to_wlr_randr(self):
        import subprocess

        import wayland_info

        def boom(_t):
            raise RuntimeError("нет Wayland")

        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.RANDR), "")

        orig = wayland_info._query_wayland
        wayland_info._query_wayland = boom
        try:
            res = wayland_info.query(timeout=1, run=run)
        finally:
            wayland_info._query_wayland = orig
        self.assertEqual(len(res["monitors"]), 3)
        self.assertFalse(res["has_ipc"])

    def test_find_toplevel(self):
        tops = [{"identifier": "a", "app_id": "steam_app_1", "title": "Diablo II"},
                {"identifier": "b", "app_id": "kitty", "title": "zsh"},
                {"identifier": "c", "app_id": "kitty", "title": "vim"}]
        self.assertEqual(find_toplevel(tops, "steam_app_1", "Diablo II"), "a")
        self.assertEqual(find_toplevel(tops, "steam_app_1", "другой заголовок"), "a")
        self.assertEqual(find_toplevel(tops, "kitty", "vim"), "c")
        self.assertIsNone(find_toplevel(tops, "kitty", "htop"))     # двое — не угадываем
        self.assertIsNone(find_toplevel(tops, "", ""))


if __name__ == "__main__":
    unittest.main()
