"""Тесты операций с окнами и вводом на имитации Wayland."""

import io
import json
import os
import re
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import daemon_link as daemon
import hands as H
import inputs
import screen
import tools
import xkb
from wayland import Monitor, Toplevel


class Clock:
    def __init__(self, step=0.005):
        self.t, self.step = 1000.0, step

    def __call__(self):
        v = self.t
        self.t += self.step
        return v

    def wall(self):
        return 1_800_000_000.0 + (self.t - 1000.0)


class FakeWay:
    """Монитор, окна с прямоугольниками и фокус, который следует за курсором."""

    def __init__(self):
        self.alive, self.fd, self.frames = True, -1, 0
        self.mon = Monitor(name="DP-2", x=0, y=0, width=1920, height=1080, active=True)
        self.monitors = {1: self.mon}
        self.toplevels: list[Toplevel] = []
        self.calls: list[tuple] = []
        self.keys: list[tuple] = []
        self.keymap = ""
        self.open("kitty", "его терминал", "k1", (10, 38, 1900, 1032))

    def connect(self):
        pass

    def pump(self, timeout=0.0):
        return 0

    def active(self):
        return self.mon

    def snapshot(self):
        return [self.mon.public()]

    def canvas(self):
        return 0, 0, 1920, 1080

    def wait_frame(self, after, timeout):
        self.frames += 1
        return True

    def move(self, x, y):
        self.calls.append(("move", x, y))
        for t in self.toplevels:
            rx, ry, rw, rh = t.rect
            if rx <= x < rx + rw and ry <= y < ry + rh:
                self.focus(t)
                break

    def focus(self, t):
        self.mon.appid, self.mon.title, self.mon.geom = t.app_id, t.title, tuple(t.rect)

    def button(self, btn, state):
        self.calls.append(("button", btn, state))

    def scroll(self, clicks, horizontal=False):
        self.calls.append(("scroll", clicks, horizontal))

    def key(self, code, state):
        self.keys.append((code, state))

    def modifiers(self, depressed=0, latched=0, locked=0, group=0):
        self.calls.append(("mods", depressed))

    def set_keymap(self, text):
        self.keymap = text
        self.calls.append(("keymap", text))

    # --- сцена
    def open(self, app_id, title, ident, rect):
        t = Toplevel(identifier=ident, app_id=app_id, title=title)
        t.rect = rect
        self.toplevels.append(t)
        self.focus(t)
        return t

    def close(self, ident):
        self.toplevels = [t for t in self.toplevels if t.identifier != ident]
        self.focus(self.toplevels[0])

    # --- что она сделала
    def presses(self):
        return [c for c in self.calls if c[0] in ("button", "mods", "scroll")]

    def typed(self):
        """Нажатые клавиши по последней раскладке: имя keysym на каждое нажатие."""
        syms = re.findall(r"\[ (\w+) \]", self.keymap)
        return [syms[code - 8] for code, state in self.keys if state == 1]


class FakeInputs:
    def __init__(self, clock, idle=100.0):
        self.clock, self.base, self.t0 = clock, idle, clock.t
        self.watching = 3
        self.fds = {}
        self._touch = False
        self.polled = 0

    def idle(self):
        return self.base + (self.clock.t - self.t0)

    def poll(self, timeout=0.0):
        self.polled += 1
        if self._touch:
            self._touch = False
            return True
        return False

    def rescan(self):
        pass

    def touch(self):
        self._touch = True


class FakeDaemon:
    def __init__(self, inputs):
        self.inputs = inputs
        self.locked = self.recording = False
        self.down = False
        self.gates = 0

    def gate(self):
        self.gates += 1
        if self.down:
            raise daemon.DaemonError("демон Хизер не отвечает: [Errno 111]")
        return {"locked": self.locked, "recording": self.recording, "away": False}


HER = {"app_id": "google-chrome", "title": "Её страница — Google Chrome", "ident": "h1",
       "rect": (970, 38, 940, 1032)}
HIS = {"app_id": "google-chrome", "title": "Его страница — Google Chrome", "ident": "x1",
       "rect": (10, 38, 950, 1032)}
HEAD = "[Desktop Entry]\nType=Application\n"
APP = {
    "demo.desktop": HEAD + "Name=Демо\nExec=demo %U\nTerminal=false\n",
    "kitty.desktop": HEAD + "Name=Kitty\nExec=kitty\nTerminal=true\n",
    "editor.desktop": HEAD + "Name=Редактор\nExec=/usr/bin/gedit\nTerminal=false\n",
    "google-chrome.desktop": HEAD + "Name=Google Chrome\nExec=/usr/bin/google-chrome-stable %U\n",
}
DEMO = {"app_id": "demo", "title": "Демо — окно", "ident": "n1", "rect": (970, 38, 940, 1032)}


class Rig:
    def __init__(self, apps=APP, **cfg):
        self.tmp = tempfile.TemporaryDirectory(prefix="hz-hands-")
        root = Path(self.tmp.name)
        self.apps = root / "apps"
        self.apps.mkdir()
        for name, body in apps.items():
            (self.apps / name).write_text(body, "utf-8")
        (root / "config.json").write_text(json.dumps(cfg), "utf-8")
        self.clock = Clock()
        self.way = FakeWay()
        self.inputs = FakeInputs(self.clock)
        self.daemon = FakeDaemon(self.inputs)
        self.spawned: list[list[str]] = []
        self.on_spawn = lambda cmd: None
        self.h = H.Hands(way=self.way, inputs=self.inputs, asker=self.daemon,
                         config_file=root / "config.json", state_file=root / "state" / "mine.json",
                         shots=root / "shots", spawn=self._spawn, clock=self.clock,
                         wall=self.clock.wall)
        patcher = mock.patch.object(H, "DESKTOP_DIRS", [self.apps])
        patcher.start()
        self._cleanups = [patcher.stop, self.tmp.cleanup]
        self.h.connect()                      # старт: открыто только его окно

    def _spawn(self, cmd):
        self.spawned.append(cmd)
        self.on_spawn(cmd)

    def close(self):
        for c in reversed(self._cleanups):
            c()

    def open(self, app_id, title, ident, rect, hers=False):
        """Новое окно; как в dwl, рядом с ним его терминал занимает только левую половину."""
        self.way.toplevels[0].rect = (10, 38, 950, 1032)
        top = self.way.open(app_id, title, ident, rect)
        if hers:
            self.h._accepting = True
        self.h.pump(0)
        self.h._accepting = False
        if hers:                                  # как после hands_launch: окно в фокусе
            self.h.mine[-1]["geom"] = list(rect)
        return top

    def hers(self, **over):
        return self.open(**{**HER, **over}, hers=True)

    def mine_ids(self):
        return sorted(e["identifier"] for e in self.h.mine)

    def call(self, name, **args):
        return tools.Server(self.h).call(name, args)


def ok(result):
    return not result["isError"], result["content"][0]["text"]


def with_rig(case, rig):
    case.addCleanup(rig.close)
    return rig


# ====================================================================== программы
class AppsTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())

    def test_by_id_title_and_binary(self):
        self.assertEqual(H.find_app("demo").title, "Демо")
        self.assertEqual(H.find_app("Редактор").exec, ["/usr/bin/gedit"])
        self.assertEqual(H.find_app("gedit").ident, "editor")
        self.assertIsNone(H.find_app("нет-такой"))
        self.assertIsNone(H.find_app("../demo"))
        self.assertIsNone(H.find_app("a/b"))
        self.assertIsNone(H.find_app(""))
        self.assertTrue(H.find_app("demo").takes_arg)
        self.assertFalse(H.find_app("gedit").takes_arg)
        self.assertTrue(H.find_app("kitty").terminal)

    def test_split_exec(self):
        self.assertEqual(H._split_exec("demo --new %U"), (["demo", "--new"], True))
        self.assertEqual(H._split_exec('/opt/app %f --x "y z"'), (["/opt/app", "--x", "y z"], True))
        self.assertEqual(H._split_exec("/opt/a\\ b/app %u"), (["/opt/a b/app"], True))
        self.assertEqual(H._split_exec("app %%d %%F"), (["app", "%d", "%F"], False))
        self.assertEqual(H._split_exec("app %k"), (["app", "%k"], False))

    def test_hidden_and_broken_entries(self):
        (self.rig.apps / "hide.desktop").write_text(
            HEAD + "Name=X\nExec=x\nNoDisplay=true\n", "utf-8")
        (self.rig.apps / "link.desktop").write_text(HEAD + "Type=Link\nName=Y\nURL=https://x\n")
        (self.rig.apps / "bad.desktop").write_text("[Desktop Entry]\nName=Z\n", "utf-8")
        self.assertIsNone(H.find_app("hide"))
        self.assertIsNone(H.find_app("link"))
        self.assertIsNone(H.find_app("bad"))


# ====================================================================== запуск
class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())
        self.h = self.rig.h

    def test_firefox_requires_consent_even_under_an_alias(self):
        (self.rig.apps / "browser.desktop").write_text(HEAD + "Name=Browser\nExec=/usr/bin/firefox %U\n")
        good, text = ok(self.rig.call("hands_launch", app="browser"))
        self.assertFalse(good)
        self.assertIn("connect", text)
        self.assertEqual(self.rig.spawned, [])

    def test_new_window_becomes_hers_with_geometry(self):
        self.rig.on_spawn = lambda cmd: self.rig.way.open(**DEMO)
        good, text = ok(self.rig.call("hands_launch", app="Демо", url_or_file="https://example.org"))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.spawned, [["demo", "https://example.org"]])
        self.assertEqual([(e["app_id"], e["title"], e["geom"]) for e in self.h.mine],
                         [("demo", "Демо — окно", [970, 38, 940, 1032])])
        self.assertIn("запомнила", text.lower())
        saved = json.loads(self.h.state_file.read_text("utf-8"))
        self.assertEqual([w["identifier"] for w in saved["windows"]], ["n1"])

    def test_window_of_his_running_app_is_hers_only_by_identifier(self):
        self.rig.open(**HIS)                                # его окно той же программы
        self.rig.on_spawn = lambda cmd: self.rig.way.open(**HER)
        good, text = ok(self.rig.call("hands_launch", app="google-chrome"))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.mine_ids(), ["h1"])

    def test_single_instance_reuses_his_window(self):
        self.rig.open("demo", "его демо", "x9", (970, 38, 940, 1032))
        good, text = ok(self.rig.call("hands_launch", app="demo"))
        self.assertEqual(self.rig.mine_ids(), [])
        self.assertIn("нового окна не увидела", text)

    def test_terminal_launches_too(self):
        """Списка запретов больше нет: терминал — обычная программа."""
        self.rig.on_spawn = lambda cmd: self.rig.way.open("kitty", "её терминал", "k2",
                                                          (970, 38, 940, 1032))
        good, text = ok(self.rig.call("hands_launch", app="kitty"))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.spawned, [["kitty"]])
        self.assertEqual(self.rig.mine_ids(), ["k2"])

    def test_bad_arguments(self):
        good, text = ok(self.rig.call("hands_launch", app="нет-такой"))
        self.assertFalse(good)
        self.assertIn("не нашла программу", text)
        good, text = ok(self.rig.call("hands_launch", app="gedit", url_or_file="https://x.example"))
        self.assertFalse(good)
        self.assertIn("не принимает", text)
        good, text = ok(self.rig.call("hands_launch", app="demo", url_or_file="/nonexistent/файл"))
        self.assertFalse(good)
        self.assertIn("адрес в сети", text)
        note = Path(self.rig.tmp.name) / "note.txt"
        note.write_text("x")
        self.rig.on_spawn = lambda cmd: self.rig.way.open(**DEMO)
        good, text = ok(self.rig.call("hands_launch", app="demo", url_or_file=str(note)))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.spawned, [["demo", str(note)]])

    def test_launch_waits_for_his_pause(self):
        self.rig.on_spawn = lambda cmd: self.rig.way.open(**DEMO)
        self.inputs = self.rig.inputs
        self.inputs.base = 2                               # он трогал ввод 13 с назад
        good, text = ok(self.rig.call("hands_launch", app="demo"))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.mine_ids(), ["n1"])      # запуск состоялся только после паузы


# ====================================================================== какие окна её
class OwnWindowsTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())
        self.h = self.rig.h

    def test_dialog_right_after_her_action_is_hers(self):
        self.rig.hers()
        self.h.last_act = self.rig.clock()                 # она только что нажала в своём окне
        self.rig.way.open("google-chrome", "Открыть файл", "d1", (600, 300, 700, 400))
        self.h.pump(0)
        self.assertEqual(self.rig.mine_ids(), ["d1", "h1"])

    def test_portal_dialog_right_after_her_action_is_not_hers(self):
        """Портальный диалог другого приложения в «её» не записывается (справка), действию
        это не мешает: нажимать можно в любом окне."""
        self.rig.hers()
        self.h.last_act = self.rig.clock()
        self.rig.way.open("org.freedesktop.portal.FileChooser", "Open File", "p1",
                          (600, 300, 700, 400))
        self.h.pump(0)
        self.assertEqual(self.rig.mine_ids(), ["h1"])

    def test_window_of_her_app_without_a_recent_action_is_not_hers(self):
        self.rig.hers()
        self.h.last_act = self.rig.clock() - 60
        self.rig.way.open("google-chrome", "открылось само", "n9", (600, 300, 700, 400))
        self.h.pump(0)
        self.assertEqual(self.rig.mine_ids(), ["h1"])

    def test_window_of_her_app_while_he_was_in_his_own_window_is_not_hers(self):
        self.rig.hers()
        self.rig.way.focus(self.rig.way.toplevels[0])      # он вернулся в свой терминал
        self.h.pump(0)
        self.h.last_act = self.rig.clock()
        self.rig.way.open("google-chrome", "его новое окно", "n9", (600, 300, 700, 400))
        self.h.pump(0)
        self.assertEqual(self.rig.mine_ids(), ["h1"])

    def test_terminal_window_during_launch_is_hers_too(self):
        """Окно чужого приложения сразу после её действия в «её» не записывается, а открытое
        во время её запуска (_accepting) — записывается. Это только справка, действию не мешает."""
        self.rig.hers()
        self.h.last_act = self.rig.clock()
        self.rig.way.open("kitty", "новый терминал", "k9", (600, 300, 700, 400))
        self.h.pump(0)
        self.assertEqual(self.rig.mine_ids(), ["h1"])
        self.h._accepting = True                            # идёт hands_launch
        self.rig.way.open("org.telegram.desktop", "Telegram", "tg", (600, 300, 700, 400))
        self.h.pump(0)
        self.h._accepting = False
        self.assertEqual(self.rig.mine_ids(), ["h1", "tg"])

    def test_closed_window_drops_out_and_title_follows(self):
        top = self.rig.hers()
        top.title = "Новая вкладка — Google Chrome"
        self.rig.way.mon.title = top.title
        self.h.pump(0)
        self.assertEqual(self.h.mine[0]["title"], "Новая вкладка — Google Chrome")
        self.rig.way.close("h1")
        self.h.pump(0)
        self.assertEqual(self.h.mine, [])
        self.assertEqual(json.loads(self.h.state_file.read_text("utf-8"))["windows"], [])

    def fresh(self):
        return H.Hands(way=self.rig.way, inputs=FakeInputs(Clock()), asker=FakeDaemon(self.rig.inputs),
                       state_file=self.h.state_file, shots=Path(self.rig.tmp.name) / "shots",
                       clock=self.rig.clock, wall=self.rig.clock.wall)

    def test_restart_keeps_still_open_window_and_marks_the_rest_foreign(self):
        self.rig.hers()
        self.rig.way.open("google-chrome", "открылось, пока нас не было", "n9",
                          (600, 300, 700, 400))
        self.rig.way.close("h1")
        fresh = self.fresh()
        fresh.connect()
        self.assertEqual(fresh.mine, [])

    def test_restart_drops_windows_closed_meanwhile(self):
        self.rig.hers()
        self.rig.way.close("h1")
        fresh = self.fresh()
        fresh.connect()
        self.assertEqual(fresh.mine, [])


# ====================================================================== ворота
class GateTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())
        self.h = self.rig.h
        self.rig.hers()

    def test_locked_screen(self):
        self.rig.daemon.locked = True
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertFalse(good)
        self.assertIn("заблокирован", text)
        self.assertEqual(self.rig.way.presses(), [])

    def test_recording(self):
        self.rig.daemon.recording = True
        good, text = ok(self.rig.call("hands_type", text="привет"))
        self.assertFalse(good)
        self.assertIn("запись экрана", text)
        self.assertEqual(self.rig.way.keys, [])

    def test_daemon_down(self):
        self.rig.daemon.down = True
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertFalse(good)
        self.assertIn("не узнала", text)
        self.assertEqual(self.rig.way.presses(), [])

    def test_no_input_devices(self):
        self.rig.inputs.watching = 0
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertFalse(good)
        self.assertIn("не вижу устройств ввода", text)
        self.assertEqual(self.rig.way.presses(), [])

    def test_waits_for_his_pause_then_gives_up(self):
        self.rig.inputs.base = -10**6                     # он всё время за вводом
        self.h.cfg["wait_sec"] = 0.2
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertFalse(good)
        self.assertIn("трогает мышь или клавиатуру", text)
        self.assertEqual(self.rig.way.presses(), [])

    def test_waits_until_he_goes_idle(self):
        self.rig.inputs.base = 10                          # не трогал 10 с — нужно 15
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.way.presses(), [("button", 0x110, 1), ("button", 0x110, 0)])


# ====================================================================== действия
class ActionsTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())
        self.h = self.rig.h
        self.rig.hers()

    def test_click_in_her_window(self):
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.way.presses(), [("button", 0x110, 1), ("button", 0x110, 0)])
        self.assertIn("google-chrome", text)

    def test_click_and_type_in_his_window(self):
        """Ограничение «только её окна» снято: чужое окно — тоже окно."""
        self.rig.open(**HIS)                                # его окно той же программы
        self.rig.way.focus(self.rig.way.toplevels[1])       # в фокусе — его окно Chrome
        good, text = ok(self.rig.call("hands_type", text="привет"))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.way.typed(), [xkb.char_keysym(c) for c in "привет"])
        good, text = ok(self.rig.call("hands_click", x=300, y=500))   # под точкой — его терминал
        self.assertTrue(good, text)
        self.assertIn("kitty", text)
        self.assertEqual(self.rig.way.presses(), [("button", 0x110, 1), ("button", 0x110, 0)])

    def test_double_click_and_buttons(self):
        ok(self.rig.call("hands_click", x=1400, y=500, button="right", count=2))
        self.assertEqual(self.rig.way.presses(), [("button", 0x111, 1), ("button", 0x111, 0)] * 2)
        for args in ({"count": 4}, {"button": "side"}, {"x": "много"}, {}):
            good, _ = ok(self.rig.call("hands_click", y=500, **args))
            self.assertFalse(good, args)

    def test_two_windows_with_one_title(self):
        """Одинаковые заголовки больше не блокируют: печатает в окно в фокусе."""
        self.rig.hers(ident="h2", title=HER["title"], rect=(10, 38, 950, 1032))
        good, text = ok(self.rig.call("hands_type", text="а"))
        self.assertTrue(good, text)
        self.assertEqual(len(self.rig.way.keys), 2)

    def test_his_input_interrupts_a_click(self):
        self.rig.inputs.touch()                              # он тронул ввод в момент щелчка
        good, text = ok(self.rig.call("hands_click", x=1400, y=500))
        self.assertFalse(good)
        self.assertIn("тронул", text)
        self.assertEqual(self.rig.way.presses(), [])

    def test_type_in_her_window(self):
        text = "Привет, мир 42!"
        good, out = ok(self.rig.call("hands_type", text=text))
        self.assertTrue(good, out)
        self.assertEqual(self.rig.way.typed(), [xkb.char_keysym(c) for c in text])
        self.assertIn("Напечатала 15 знаков", out)
        self.assertEqual([c for c, s in self.rig.way.keys if s == 1],
                         [c for c, s in self.rig.way.keys if s == 0])

    def test_long_text_and_empty_are_refused(self):
        good, text = ok(self.rig.call("hands_type", text=""))
        self.assertFalse(good)
        good, text = ok(self.rig.call("hands_type", text="я" * (H.TEXT_MAX + 1)))
        self.assertFalse(good)
        self.assertIn("раздели", text)
        self.assertEqual(self.rig.way.keys, [])

    def test_his_input_interrupts_typing_with_a_count(self):
        real, n = self.rig.inputs.poll, [0]

        def poll(timeout=0.0):
            n[0] += 1
            if n[0] == 60:
                self.rig.inputs.touch()
            return real(timeout)

        self.rig.inputs.poll = poll
        good, text = ok(self.rig.call("hands_type", text="abcdefghijklmnop"))
        self.assertFalse(good)
        self.assertIn("тронул", text)
        self.assertIn("Напечатано", text)
        pressed = [c for c, s in self.rig.way.keys if s == 1]
        self.assertEqual(len(self.rig.way.keys), 2 * len(pressed), "ни одна клавиша не осталась нажатой")
        self.assertLess(len(pressed), 16)

    def test_focus_leaving_interrupts_typing(self):
        real = self.rig.inputs.poll

        def poll(timeout=0.0):
            if self.rig.way.keys:
                self.rig.way.open("demo", "чужое окно поверх", "pop", (0, 0, 1920, 1080))
            return real(timeout)

        self.rig.inputs.poll = poll
        good, text = ok(self.rig.call("hands_type", text="abcdefghijklmnop"))
        self.assertFalse(good)
        self.assertIn("другое окно", text)
        self.assertLess(len(self.rig.way.keys), 32)

    def test_dialog_of_her_app_mid_typing_stops_typing(self):
        real = self.rig.inputs.poll

        def poll(timeout=0.0):
            if self.rig.way.keys:
                self.rig.way.open("google-chrome", "Сохранить изменения?", "d1",
                                  (600, 300, 700, 400))
            return real(timeout)

        self.rig.inputs.poll = poll
        good, text = ok(self.rig.call("hands_type", text="abcdefghijklmnop"))
        self.assertFalse(good)
        self.assertIn("другое окно (google-chrome — «Сохранить изменения?»)", text)
        self.assertLess(len(self.rig.way.keys), 32)

    def test_key_combos(self):
        good, text = ok(self.rig.call("hands_key", keys=["ctrl+a", "Return", "alt+F4"]))
        self.assertTrue(good, text)
        self.assertEqual(self.rig.way.presses(), [("mods", 4), ("mods", 0), ("mods", 0),
                                                  ("mods", 8), ("mods", 0)])
        maps = [c[1] for c in self.rig.way.calls if c[0] == "keymap"]
        self.assertEqual([re.findall(r"\[ (\w+) \]", m)[0] for m in maps], ["a", "Return", "F4"])
        good, text = ok(self.rig.call("hands_key", keys="ctrl+s"))
        self.assertTrue(good, text)
        self.assertIn("ctrl+s", text)

    def test_forbidden_keys_are_refused_before_any_gate(self):
        cases = {"super+q": "Super", "win+e": "Super", "ctrl+super": "Super", "super": "Super",
                 "Print": "не знаю клавишу", "F19": "не знаю клавишу", "volup": "не знаю клавишу",
                 "ctrl": "нужна клавиша", "ctrl+": "нужна клавиша", "": "сочетание"}
        for keys, needle in cases.items():
            good, text = ok(self.rig.call("hands_key", keys=keys))
            self.assertFalse(good, keys)
            self.assertIn(needle, text, keys)
        self.assertEqual(self.rig.way.keys, [])
        self.assertEqual(self.rig.daemon.gates, 0)

    def test_scroll_and_drag(self):
        good, text = ok(self.rig.call("hands_scroll", x=1400, y=500, clicks=-3))
        self.assertTrue(good, text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "scroll"],
                         [("scroll", -1.0, False)] * 3)
        self.rig.way.calls.clear()
        good, text = ok(self.rig.call("hands_drag", x1=1200, y1=500, x2=1500, y2=600))
        self.assertTrue(good, text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "button"],
                         [("button", 0x110, 1), ("button", 0x110, 0)])
        moves = [c for c in self.rig.way.calls if c[0] == "move"]
        self.assertGreater(len(moves), 5)
        self.assertEqual(moves[-1], ("move", 1500, 600))
        for args in ({"clicks": 0}, {"clicks": 99}):
            good, _ = ok(self.rig.call("hands_scroll", x=1400, y=500, **args))
            self.assertFalse(good, args)

    def test_drag_releases_button_when_interrupted(self):
        real, n = self.rig.inputs.poll, [0]

        def poll(timeout=0.0):
            n[0] += 1
            if n[0] == 80:
                self.rig.inputs.touch()
            return real(timeout)

        self.rig.inputs.poll = poll
        good, text = ok(self.rig.call("hands_drag", x1=1200, y1=500, x2=1800, y2=900))
        self.assertFalse(good)
        self.assertIn("тронул", text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "button"],
                         [("button", 0x110, 1), ("button", 0x110, 0)])

    def test_drag_between_windows(self):
        """Перетаскивание между окнами разрешено."""
        self.rig.open(**HIS)
        good, text = ok(self.rig.call("hands_drag", x1=1200, y1=500, x2=100, y2=500))
        self.assertTrue(good, text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "button"],
                         [("button", 0x110, 1), ("button", 0x110, 0)])

    def test_close(self):
        real = self.h._combo

        def combo(mods, sym):
            real(mods, sym)
            self.rig.way.close("h1")

        self.h._combo = combo
        good, text = ok(self.rig.call("hands_close"))
        self.assertTrue(good, text)
        self.assertIn("Закрыла окно google-chrome", text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "mods"],
                         [("mods", 8), ("mods", 0)])
        self.assertEqual(self.rig.mine_ids(), [])

    def test_close_fallback_then_his_window(self):
        good, text = ok(self.rig.call("hands_close"))       # окно не закрывается
        self.assertTrue(good)
        self.assertIn("осталось открытым", text)
        self.assertEqual([c for c in self.rig.way.calls if c[0] == "mods"],
                         [("mods", 8), ("mods", 0), ("mods", 65), ("mods", 0)])
        self.rig.open(**HIS)                                # в фокусе его окно
        good, text = ok(self.rig.call("hands_close"))
        self.assertTrue(good)                               # его окно тоже можно закрыть
        self.assertIn("осталось открытым", text)


# ====================================================================== смотреть
class LookTest(unittest.TestCase):
    def setUp(self):
        self.rig = with_rig(self, Rig())
        self.h = self.rig.h
        self.rig.hers()
        self.shots, self.ocr_words = [], []

        def shot(path, region=None, monitor=None):
            self.shots.append((region, monitor))
            return (region[2], region[3]) if region else (1920, 1080)

        for patcher in (mock.patch.object(H.screen, "shot", shot),
                        mock.patch.object(H.screen, "ocr", lambda image, langs=None: self.ocr_words)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_look_default_is_her_window(self):
        good, text = ok(self.rig.call("hands_look"))
        self.assertTrue(good, text)
        self.assertEqual(self.shots[-1], ((970, 38, 940, 1032), None))
        self.assertIn("от 970,38, размер 940×1032", text)
        self.assertIn("(970 + px, 38 + py)", text)
        self.assertIn(str(self.h.shots), text)

    def test_look_monitor_region_and_errors(self):
        self.rig.way.mon.name = "DP-2"
        good, _ = ok(self.rig.call("hands_look", monitor="DP-2"))
        self.assertTrue(good)
        self.assertEqual(self.shots[-1], ((0, 0, 1920, 1080), None))
        good, text = ok(self.rig.call("hands_look", monitor="all"))
        self.assertEqual(self.shots[-1], ((0, 0, 1920, 1080), None))
        good, _ = ok(self.rig.call("hands_look", region=[1900, 1000, 500, 500]))
        self.assertEqual(self.shots[-1], ((1900, 1000, 20, 80), None), "обрезано по краю экрана")
        for args in ({"monitor": "nope"}, {"region": [10, 10, 5, 5]}, {"region": [1, 2, 3]},
                     {"region": [5000, 10, 100, 100]}):
            good, text = ok(self.rig.call("hands_look", **args))
            self.assertFalse(good, args)

    def test_scale_note_when_image_differs(self):
        with mock.patch.object(H.screen, "shot", lambda p, region=None, monitor=None: (470, 516)):
            good, text = ok(self.rig.call("hands_look"))
        self.assertTrue(good)
        self.assertIn("умножай на 2.000", text)

    def test_find_gives_screen_coordinates(self):
        self.ocr_words = [{"text": "Сохранить", "x": 100, "y": 50, "w": 200, "h": 30},
                          {"text": "Отмена", "x": 400, "y": 50, "w": 150, "h": 30}]
        good, text = ok(self.rig.call("hands_find", text="сохранить"))
        self.assertTrue(good, text)
        self.assertIn("Найдено 1 (точно)", text)
        self.assertIn("центр 1170, 103", text)             # 970 + 200, 38 + 65
        good, text = ok(self.rig.call("hands_find", text="этого нет"))
        self.assertIn("Найдено 0", text)
        good, _ = ok(self.rig.call("hands_find", text="  "))
        self.assertFalse(good)

    def test_windows_and_forget(self):
        self.rig.open(**HIS)
        good, text = ok(self.rig.call("hands_windows"))
        self.assertTrue(good)
        self.assertIn("DP-2 [0,0 1920×1080] — активный", text)
        self.assertIn("[её] google-chrome", text)
        self.assertIn("[не её] google-chrome", text)
        self.assertIn("[не её] kitty", text)
        self.assertIn("Запомнены как открытые ею (1):", text)
        good, text = ok(self.rig.call("hands_forget"))
        self.assertTrue(good)
        self.assertEqual(self.h.mine, [])
        self.assertEqual(json.loads(self.h.state_file.read_text("utf-8"))["windows"], [])

    def test_status(self):
        text = self.rig.call("hands_status")["content"][0]["text"]
        self.assertIn("устройств ввода 3", text)
        self.assertIn("действовать можно", text)
        self.assertIn("экран не заблокирован", text)
        self.assertIn("1) google-chrome — «Её страница — Google Chrome» [970,38 940×1032]", text)
        self.assertIn("— окно есть", text)
        self.rig.inputs.base = 0
        self.rig.daemon.locked = True
        text = self.rig.call("hands_status")["content"][0]["text"]
        self.assertIn("экран заблокирован", text)
        self.assertIn("из 15", text)


# ====================================================================== сервер
class ServerTest(unittest.TestCase):
    def test_errors_are_tool_errors_not_crashes(self):
        h = mock.Mock()
        h.status.side_effect = RuntimeError("взрыв")
        r = tools.Server(h).call("hands_status", {})
        self.assertTrue(r["isError"])
        self.assertIn("руки сломались", r["content"][0]["text"])
        h.click = mock.Mock(side_effect=H.HandsError("нельзя"))
        self.assertTrue(tools.Server(h).call("hands_click", {"x": 1, "y": 2})["isError"])
        self.assertTrue(tools.Server(h).call("nope", {})["isError"])

    def test_protocol(self):
        h = mock.Mock()
        h.status.return_value = "статус"
        s = tools.Server(h)
        req = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        self.assertEqual(json.loads(s.respond(json.dumps(req)))["result"]["serverInfo"]["name"],
                         "hands")
        r = json.loads(s.respond(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                             "params": {"name": "hands_status", "arguments": {}}})))
        self.assertEqual(r["result"]["content"][0]["text"], "статус")
        self.assertIsNone(s.respond(json.dumps({"jsonrpc": "2.0", "method": "notifications/x"})))
        self.assertIn("не JSON", json.loads(s.respond("мусор"))["error"]["message"])
        names = [t["name"] for t in s.handle({"method": "tools/list"})["tools"]]
        self.assertEqual(names, ["hands_status", "hands_launch", "hands_windows", "hands_look",
                                 "hands_find", "hands_click", "hands_type", "hands_key",
                                 "hands_scroll", "hands_drag", "hands_close", "hands_forget"])
        for t in tools.TOOLS:
            self.assertTrue(t["description"] and t["inputSchema"]["type"] == "object", t["name"])

    def test_serve_reads_calls_between_events(self):
        h = mock.Mock()
        h.fds.return_value = []
        h.status.return_value = "ок"
        r, w = os.pipe()
        line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "hands_status", "arguments": {}}}) + "\n"
        os.write(w, line.encode())
        os.close(w)
        out = io.StringIO()
        with os.fdopen(r, "r") as stdin:
            tools.serve(tools.Server(h), stdin, out)
        self.assertEqual(json.loads(out.getvalue())["result"]["content"][0]["text"], "ок")
        self.assertGreaterEqual(h.pump.call_count, 1)

    @staticmethod
    def _run(h, *parts: bytes, gap: float = 0.0) -> list[dict]:
        """serve() на трубе: части пакета уходят в stdin по очереди (gap — пауза между ними),
        как их может прочитать сервер из сокета. Возвращает ответы — объекты JSON."""
        r, w = os.pipe()
        out = io.StringIO()

        def feed():
            for i, part in enumerate(parts):
                if i and gap:
                    time.sleep(gap)
                os.write(w, part)
            os.close(w)

        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
        with os.fdopen(r, "r") as stdin:
            tools.serve(tools.Server(h), stdin, out)
        writer.join(5)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_serve_answers_every_request_of_one_packet(self):
        """1.0.1: уведомление и tools/list приходят в сокет вместе, а Claude Code канал не
        закрывает. readline() через буфер TextIOWrapper забирал все строки сразу, select же
        смотрит только на сокет — всё, кроме первой, ждало закрытия канала, и Claude Code
        не получал список инструментов. (На закрытой трубе старый код проходил: EOF тоже
        «готов», и буфер в конце вытягивался.)"""
        h = mock.Mock()
        h.fds.return_value = []
        packet = "".join(json.dumps(o) + "\n" for o in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"}))
        r, w = os.pipe()
        os.write(w, packet.encode())                  # весь пакет сразу; писатель канал держит
        out = io.StringIO()
        reader = os.fdopen(r, "r")
        self.addCleanup(reader.close)
        loop = threading.Thread(target=tools.serve, daemon=True,
                                args=(tools.Server(h), reader, out))
        loop.start()
        deadline = time.monotonic() + 2.0
        while out.getvalue().count("\n") < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        got = out.getvalue()
        os.close(w)
        loop.join(5)
        answers = [json.loads(x) for x in got.splitlines()]
        self.assertEqual([a["id"] for a in answers], [1, 2, 3])
        self.assertEqual([t["name"] for t in answers[1]["result"]["tools"]],
                         [t["name"] for t in tools.TOOLS])
        self.assertFalse(loop.is_alive())

    def test_serve_assembles_a_request_split_across_reads(self):
        """Строка придёт по частям — в том числе посреди многобайтной буквы: ответ один."""
        h = mock.Mock()
        h.fds.return_value = []
        raw = (json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n").encode()
        answers = self._run(h, raw[:12], raw[12:], gap=0.05)
        self.assertEqual([a["id"] for a in answers], [7])
        raw = (json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping",
                           "params": {"т": "ok"}}, ensure_ascii=False) + "\n").encode()
        inside = raw.index("т".encode()) + 1            # посередине двухбайтовой «т»
        answers = self._run(h, raw[:inside], raw[inside:], gap=0.05)
        self.assertEqual([a["id"] for a in answers], [8])

    def test_serve_does_not_spin_when_the_owner_touches_input(self):
        """1.0.1: до первого инструмента нет соединения с Wayland, и pump возвращался до чтения
        ввода. Первое движение хозяина оставляло устройство «готовым», select возвращался
        мгновенно — сервер жёг целое ядро. Теперь ввод читается всегда."""
        with tempfile.TemporaryDirectory(prefix="hz-hands-") as d:
            clock = Clock(step=0)
            way = FakeWay()

            def no_wayland(timeout=0.0):
                raise H.WaylandError("нет соединения с Wayland")
            way.pump = no_wayland
            r, w = os.pipe()
            os.write(w, struct.pack("<QQHHi", 0, 0, inputs.EV_KEY, 30, 1))   # одно нажатие
            real = inputs.Inputs.__new__(inputs.Inputs)
            real.root, real.clock, real.last, real.fds = "/nonexistent", clock, clock(), {r: "event9"}
            h = H.Hands(way=way, inputs=real, asker=FakeDaemon(real), spawn=lambda cmd: None,
                        config_file=Path(d) / "config.json", state_file=Path(d) / "mine.json",
                        shots=Path(d) / "shots", clock=clock, wall=clock.wall)
            pumps: list[float] = []
            orig = h.pump
            h.pump = lambda timeout=0.0: (pumps.append(timeout), orig(timeout))[1]
            sr, sw = os.pipe()
            out = io.StringIO()
            reader = os.fdopen(sr, "r")
            self.addCleanup(reader.close)
            loop = threading.Thread(target=tools.serve, daemon=True,
                                    args=(tools.Server(h), reader, out))
            loop.start()
            time.sleep(0.4)
            turns = len(pumps)
            os.write(sw, (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n").encode())
            time.sleep(0.2)
            os.close(sw)
            loop.join(5)
            os.close(w)
        self.assertLessEqual(turns, 2, "цикл крутится вхолостую")     # раньше — тысячи оборотов
        self.assertTrue(h.touched, "движение хозяина не замечено")
        self.assertEqual(real.idle(), 0.0)
        self.assertFalse(loop.is_alive())
        self.assertEqual([a["id"] for a in json.loads("[" + ",".join(out.getvalue().splitlines()) + "]")], [1])

    def test_pump_reads_input_before_wayland_connects(self):
        rig = Rig()
        self.addCleanup(rig.close)
        rig.inputs.touch()
        before = rig.inputs.polled
        with mock.patch.object(rig.way, "pump", side_effect=H.WaylandError("нет соединения")), \
                mock.patch.object(rig.h, "_sync") as sync:
            rig.h.pump(0.01)
        self.assertEqual(rig.inputs.polled, before + 1)      # ввод прочитан…
        self.assertTrue(rig.h.touched)                       # …и движение замечено
        sync.assert_not_called()                             # окна без композитора не сверяем


# ====================================================================== ввод, раскладка, экран, демон
class InputsTest(unittest.TestCase):
    def make(self):
        r, w = os.pipe()
        os.set_blocking(r, False)
        os.set_blocking(w, False)
        inp = inputs.Inputs.__new__(inputs.Inputs)
        inp.fds, inp.clock, inp.last = {r: "eventX"}, time.monotonic, 0.0
        return inp, r, w

    def test_only_key_motion_and_touch_count_as_input(self):
        inp, r, w = self.make()
        ev = lambda kind, code=0, value=0: struct.pack("<qqHHi", 0, 0, kind, code, value)  # noqa: E731
        os.write(w, ev(0x00) * 2)                          # EV_SYN
        self.assertFalse(inp._read(r))
        os.write(w, ev(0x11, 1, 1))                        # EV_LED: Caps Lock зажгла сама клавиатура
        self.assertFalse(inp._read(r))
        os.write(w, ev(0x04, 4, 1))                        # EV_MSC: скан-код
        self.assertFalse(inp._read(r))
        os.write(w, ev(0x02, 0, 5))                        # EV_REL: мышь
        self.assertTrue(inp._read(r))
        os.write(w, ev(0x01, 30, 1) + ev(0x01, 30, 0))     # EV_KEY: клавиша
        self.assertTrue(inp._read(r))
        os.write(w, ev(0x03, 0, 40))                       # EV_ABS: тачпад
        self.assertTrue(inp._read(r))
        os.close(w)
        self.assertFalse(inp._read(r), "конец потока — не ввод")
        self.assertEqual(inp.fds, {r: "eventX"})

    def test_poll_updates_last_input(self):
        inp, r, w = self.make()
        inp.poll(0.05)
        self.assertEqual(inp.last, 0.0)
        os.write(w, struct.pack("<qqHHi", 0, 0, 0x01, 30, 1))
        self.assertTrue(inp.poll(0.1))
        self.assertGreater(inp.last, 0)
        inp.close()
        self.assertEqual(inp.fds, {})

    def test_real_devices_when_readable(self):
        if not os.access("/dev/input", os.R_OK) or not os.path.isdir("/dev/input"):
            self.skipTest("нет /dev/input")
        inp = inputs.Inputs()
        try:
            self.assertGreater(inp.watching, 0)
            self.assertGreaterEqual(inp.idle(), 0)
        finally:
            inp.close()


class XkbTest(unittest.TestCase):
    def test_symbols_and_keymap(self):
        self.assertEqual([xkb.char_keysym(c) for c in "aAй—«»\n\t"],
                         ["a", "A", "Cyrillic_shorti", "emdash", "guillemotleft",
                          "guillemotright", "Return", "Tab"])
        km = xkb.build_keymap(["a", "Cyrillic_shorti", "a"])
        self.assertIn("<H000> = 8;", km)
        self.assertIn("<H001> = 9;", km)
        self.assertNotIn("<H002>", km)                     # повторы — одна клавиша
        self.assertEqual(xkb.mod_masks(km), {"Shift": 1, "Lock": 2, "Control": 4, "Mod1": 8,
                                             "Mod2": 16, "Mod3": 32, "Mod4": 64, "Mod5": 128})

    def test_combos(self):
        self.assertEqual(xkb.parse_combo("ctrl + shift + t"), (["Control", "Shift"], "t"))
        self.assertEqual(xkb.parse_combo("Return"), ([], "Return"))
        self.assertEqual(xkb.parse_combo("alt+F4"), (["Mod1"], "F4"))
        self.assertEqual(xkb.parse_combo(" Shift + A "), (["Shift"], "A"))
        self.assertEqual(xkb.parse_combo("ctrl+ctrl+s"), (["Control"], "s"))
        self.assertEqual(xkb.parse_combo("PgUp"), ([], "Prior"))
        self.assertEqual(xkb.parse_combo("space"), ([], "space"))

    def test_refusals(self):
        for bad in ("super+q", "win+e", "meta+tab", "ctrl+super", "super", "Print", "ctrl",
                    "F19", "", "ctrl+", "volup"):
            with self.assertRaises(xkb.KeymapError, msg=bad):
                xkb.parse_combo(bad)

    def test_limits(self):
        for symbols in ([], [f"k{i}" for i in range(xkb.MAX_KEYS + 1)], ["a b"], ["a;rm"]):
            with self.assertRaises(xkb.KeymapError):
                xkb.build_keymap(symbols)


class ScreenTest(unittest.TestCase):
    WORDS = [{"text": "Сохранить", "x": 100, "y": 50, "w": 200, "h": 30},
             {"text": "как", "x": 400, "y": 50, "w": 60, "h": 30},
             {"text": "черновик", "x": 500, "y": 50, "w": 180, "h": 30},
             {"text": "Отмена,", "x": 10, "y": 100, "w": 150, "h": 30},
             {"text": "Настройки", "x": 10, "y": 150, "w": 200, "h": 30}]

    def test_find(self):
        f = screen.find(self.WORDS, "сохранить", (970, 38))
        self.assertEqual((f[0]["x"], f[0]["y"], f[0]["exact"]), (1170, 103, True))
        self.assertEqual(screen.find(self.WORDS, "как черновик")[0]["box"], [400, 50, 280, 30])
        self.assertEqual(screen.find(self.WORDS, "отмена")[0]["text"], "Отмена,")
        self.assertFalse(screen.find(self.WORDS, "настр")[0]["exact"])      # начало слова
        self.assertEqual(screen.find(self.WORDS, "нет такого"), [])
        self.assertEqual(screen.find(self.WORDS, ""), [])
        files = [{"text": f"file{i}.txt", "x": 10 * i, "y": 0, "w": 50, "h": 10} for i in range(6)]
        self.assertEqual(len(screen.find(files, "file", limit=3)), 3)
        self.assertEqual([f["text"] for f in screen.find(files, "file5")], ["file5.txt"])

    def test_norm_and_cleanup(self):
        self.assertEqual(screen.norm("  Привет,\n  мир!  "), "привет мир")
        self.assertEqual(screen.norm("Ёж"), "еж")
        d = Path(tempfile.mkdtemp(prefix="hz-shots-"))
        (d / "old.jpg").write_bytes(b"x")
        (d / "new.jpg").write_bytes(b"x")
        old = time.time() - 99999
        os.utime(d / "old.jpg", (old, old))
        self.assertEqual(screen.cleanup(d, 3600), 1)
        self.assertEqual([p.name for p in d.iterdir()], ["new.jpg"])


class DaemonTest(unittest.TestCase):
    def serve(self, answers):
        path = os.path.join(tempfile.mkdtemp(prefix="hz-ctl-"), "ctl.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.listen(4)
        got = []

        def run():
            while True:
                try:
                    c, _ = s.accept()
                except OSError:
                    return
                with c:
                    data = b""
                    while not data.endswith(b"\n"):
                        part = c.recv(65536)
                        if not part:
                            break
                        data += part
                    got.append(json.loads(data))
                    c.sendall((json.dumps(answers[len(got) - 1], ensure_ascii=False)
                               + "\n").encode())

        threading.Thread(target=run, daemon=True).start()
        self.addCleanup(s.close)
        return path, got

    def test_gate(self):
        path, got = self.serve([
            {"ok": True, "result": {"locked": True, "recording": False, "away": True}},
            {"ok": False, "result": "ошибка: нет команды gate"}])
        asker = lambda req, timeout=10.0: daemon.ask(req, timeout, path)   # noqa: E731
        self.assertEqual(daemon.gate(asker)["locked"], True)
        self.assertEqual(got[0], {"op": "gate"})
        with self.assertRaises(daemon.DaemonError):
            daemon.gate(asker)

    def test_unreachable(self):
        for path in (os.path.join(tempfile.mkdtemp(prefix="hz-ctl-"), "нет.sock"),
                     "/nonexistent/dir/sock"):
            with self.assertRaises(daemon.DaemonError):
                daemon.ask({"op": "gate"}, 1.0, path)
        with mock.patch.dict(os.environ, {"HEATHER_SOCKET": ""}):
            with self.assertRaises(daemon.DaemonError):
                daemon.ask({"op": "gate"})          # не запущена из её разговора


if __name__ == "__main__":
    unittest.main()
