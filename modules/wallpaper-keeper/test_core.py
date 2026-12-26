import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import core
from core import DEFAULTS, LIB_NAME_RE, WallError, next_allowed, parse_query, sniff
from testkit import Home, png_bytes, ts


class SniffTest(unittest.TestCase):
    def test_types(self):
        self.assertEqual(sniff(png_bytes(10, 10)), "png")
        self.assertEqual(sniff(b"\xff\xd8\xff\xe0" + b"0" * 20), "jpeg")
        self.assertEqual(sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"0" * 20), "webp")

    def test_refuses_gif_animation_and_junk(self):
        with self.assertRaisesRegex(WallError, "GIF"):
            sniff(b"GIF89a" + b"0" * 20)
        with self.assertRaisesRegex(WallError, "анимированный PNG"):
            sniff(png_bytes(10, 10, chunks=((b"acTL", b"\x00" * 8),)))
        anim_webp = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x0a\x00\x00\x00" + bytes([0x02]) + b"0" * 20
        with self.assertRaisesRegex(WallError, "WebP"):
            sniff(anim_webp)
        with self.assertRaisesRegex(WallError, "не png"):
            sniff(b"#!/bin/sh\nrm -rf /\n")
        with self.assertRaisesRegex(WallError, "не png"):
            sniff(b"")


class QueryTest(unittest.TestCase):
    def test_parse_real_output(self):
        text = (": eDP-1: 1920x1080, scale: 1, currently displaying: image: /home/demo/Pictures/a b.jpg\n"
                ": HDMI-A-2: 1080x1920, scale: 1, currently displaying: image: /home/demo/Pictures/a b.jpg\n"
                "DP-2: 1920x1080, scale: 1.5, currently displaying: color: 000000\n")
        self.assertEqual(parse_query(text), {"eDP-1": "/home/demo/Pictures/a b.jpg",
                                             "HDMI-A-2": "/home/demo/Pictures/a b.jpg", "DP-2": None})
        self.assertEqual(core.main_path(parse_query(text)), "/home/demo/Pictures/a b.jpg")
        self.assertFalse(core.all_show(parse_query(text), "/home/demo/Pictures/a b.jpg"))


class EnvTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="wk-env-")
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(os.path.join(self.dir, "wayland-0"))

    def tearDown(self):
        self.sock.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_strips_secrets_and_finds_wayland(self):
        env = core.session_env({"PATH": "/usr/bin", "HOME": "/home/x", "XDG_RUNTIME_DIR": self.dir,
                                "OPENAI_API_KEY": "1", "GITHUB_TOKEN": "2", "my_secret": "3",
                                "DB_PASSWORD": "4", "LANG": "ru_RU.UTF-8"})
        for k in ("OPENAI_API_KEY", "GITHUB_TOKEN", "my_secret", "DB_PASSWORD"):
            self.assertNotIn(k, env)
        self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-0")
        self.assertEqual(env["LANG"], "ru_RU.UTF-8")
        self.assertIn("/home/x/.local/bin", env["PATH"].split(":"))     # там лежит wal

    def test_no_wayland_is_clear_error(self):
        with self.assertRaisesRegex(WallError, "Wayland"):
            core.session_env({"XDG_RUNTIME_DIR": self.dir, "WAYLAND_DISPLAY": "wayland-9"})
        with self.assertRaisesRegex(WallError, "XDG_RUNTIME_DIR"):
            core.session_env({"XDG_RUNTIME_DIR": os.path.join(self.dir, "nope")})

    def test_run_timeout_kills(self):
        t0 = time.monotonic()
        rc, _out, err = core.run(["sleep", "30"], dict(os.environ), timeout=0.5, nice=False)
        self.assertEqual(rc, 124)
        self.assertIn("тайм-аут", err)
        self.assertLess(time.monotonic() - t0, 10)
        rc, _o, _e = core.run(["/nonexistent/prog"], dict(os.environ), timeout=1, nice=False)
        self.assertEqual(rc, 127)


class LimitsTest(unittest.TestCase):
    def st(self, times, owner=None):
        s = core.fresh_state()
        s["entries"] = [{"kind": "set", "result": "ok", "t": t} for t in times]
        s["owner_changed_at"] = owner
        return s

    def test_quiet_hours(self):
        now = ts(2026, 11, 16, 3, 0)
        t, why = next_allowed(self.st([]), DEFAULTS, now)
        self.assertEqual(t, ts(2026, 11, 16, 7, 0))
        self.assertIn("тихие часы", why[0])
        t, _ = next_allowed(self.st([]), DEFAULTS, now, force=True)
        self.assertEqual(t, now)
        cfg = dict(DEFAULTS, quiet_start="23:00", quiet_end="06:00")
        self.assertEqual(core.quiet_release(ts(2026, 11, 16, 23, 30), cfg), ts(2026, 11, 17, 6, 0))
        self.assertIsNone(core.quiet_release(ts(2026, 11, 16, 12, 0), cfg))

    def test_interval_and_owner_defer(self):
        now = ts(2026, 11, 16, 12, 0)
        t, why = next_allowed(self.st([now - 3600]), DEFAULTS, now)
        self.assertEqual(t, now + 3600)
        t, why = next_allowed(self.st([], owner=now - 1800), DEFAULTS, now)
        self.assertEqual(t, now + 9000)
        self.assertIn("хозяин", why[0])
        self.assertEqual(next_allowed(self.st([], owner=now - 1800), DEFAULTS, now, force=True)[0], now)

    def test_day_and_sliding_caps_hold_even_with_force(self):
        now = ts(2026, 11, 16, 20, 0)
        times = [ts(2026, 11, 16, 8), ts(2026, 11, 16, 11), ts(2026, 11, 16, 14)]
        t, why = next_allowed(self.st(times), DEFAULTS, now, force=True)
        # полночь — новые сутки, но за скользящие 24 ч ещё 3 смены: ждём 08:00 + 24 ч
        self.assertEqual(t, ts(2026, 11, 17, 8, 0))
        self.assertTrue(any("сегодня уже" in w for w in why))
        t, _ = next_allowed(self.st([ts(2026, 11, 15, 21), ts(2026, 11, 15, 23), ts(2026, 11, 16, 9)]),
                            DEFAULTS, now)
        self.assertEqual(t, ts(2026, 11, 16, 21, 0))       # скользящее окно

    def test_due(self):
        now = ts(2026, 11, 16, 12)
        s = self.st([now - 21 * 3600])
        self.assertTrue(core.is_due(s, DEFAULTS, now))
        self.assertFalse(core.is_due(core.fresh_state(), DEFAULTS, now))   # ещё ничего не знаю
        self.assertFalse(core.is_due(self.st([now - 5 * 3600]), DEFAULTS, now))
        self.assertFalse(core.is_due(s, DEFAULTS, ts(2026, 11, 16, 2)))    # тихие часы
        s2 = self.st([now - 21 * 3600])
        s2["entries"].append({"kind": "owner", "result": "observed", "t": now - 3600})
        self.assertFalse(core.is_due(s2, DEFAULTS, now))   # хозяин сам менял недавно


class KeeperCase(unittest.TestCase):
    def setUp(self):
        self.h = Home()
        self.k = self.h.keeper

    def tearDown(self):
        self.h.cleanup()

    def hist(self):
        return json.loads((self.h.state / "history.json").read_text())


class SetTest(KeeperCase):
    def test_success_copies_installs_and_records(self):
        src = self.h.image("gen-1.png")
        (self.h.gen / "gen-1.json").write_text(json.dumps({"seed": 777, "model": "gpt", "prompt": "x"}))
        before = src.read_bytes()
        e = self.k.set(str(src), "Вечер, Tycho и робот", tags=["вечер", "музыка"])
        self.assertEqual(e["result"], "ok")
        final = Path(e["path"])
        self.assertEqual(final.parent, self.h.lib)
        self.assertRegex(final.name, r"^20261116-1200-vecher-tycho-i-robot\.png$")
        self.assertTrue(LIB_NAME_RE.match(final.name))
        self.assertEqual(final.read_bytes(), before)              # без увеличения — та же картинка
        self.assertEqual(src.read_bytes(), before)                # оригинал на месте
        self.assertEqual(self.h.screen(), str(final))
        self.assertEqual(e["source"], {"file": "gen-1.png", "seed": 777, "model": "gpt"})
        h = self.hist()
        self.assertEqual(h["expected"], str(final))
        self.assertEqual(h["entries"][-1]["tags"], ["вечер", "музыка"])
        self.assertIn(f"script {final}", self.h.calls())
        self.assertEqual([p.name for p in self.h.lib.iterdir()], [final.name])   # временных нет
        self.assertFalse((self.h.fake / "leaked_env").exists())

    def test_relative_path_and_media_root(self):
        self.h.image("m.png", where=self.h.media)
        e = self.k.set("media/m.png", "из чата")
        self.assertEqual(e["result"], "ok")

    def test_whitelist(self):
        outside = self.h.dir / "outside.png"
        outside.write_bytes(png_bytes(2560, 1440))
        for bad in (str(outside), str(self.h.gen / ".." / ".." / ".." / "outside.png"), "/etc/passwd", ""):
            with self.assertRaisesRegex(WallError, "только из|path"):
                self.k.set(bad, "x")
        (self.h.gen / "link.png").symlink_to(outside)
        with self.assertRaisesRegex(WallError, "только из"):
            self.k.set(str(self.h.gen / "link.png"), "x")
        with self.assertRaisesRegex(WallError, "файла нет"):
            self.k.set(str(self.h.gen / "nope.png"), "x")
        self.assertEqual(self.h.screen(), str(self.h.owner_wall))

    def test_why_required(self):
        with self.assertRaisesRegex(WallError, "why"):
            self.k.set(str(self.h.image()), "  ")

    def test_checks(self):
        cases = [
            (dict(w=1000, h=600), "мала"),
            (dict(w=2560, h=2560), "соотношение"),
            (dict(w=4000, h=1000), "соотношение"),
            (dict(data=png_bytes(2560, 1440, chunks=((b"tEXt", b"CORRUPT"),))), "битая"),
            (dict(data=b"GIF89a" + b"0" * 64), "GIF"),
            (dict(data=b"hello world, not an image"), "не png"),
        ]
        for i, (kw, msg) in enumerate(cases):
            with self.subTest(msg=msg):
                p = self.h.image(f"c{i}.png", **kw)
                with self.assertRaisesRegex(WallError, msg):
                    self.k.set(str(p), "проверка")
        self.h.flag("stddev", "0.004")
        with self.assertRaisesRegex(WallError, "однотонная"):
            self.k.set(str(self.h.image("flat.png")), "проверка")
        self.h.unflag("stddev")
        (self.h.state / "config.json").write_text(json.dumps({"max_file_mb": 0.00001}))
        with self.assertRaisesRegex(WallError, "МБ"):
            self.k.set(str(self.h.image("big.png")), "проверка")
        self.assertEqual([p for p in self.h.lib.iterdir()], [])     # ничего не осталось
        self.assertEqual(self.h.screen(), str(self.h.owner_wall))
        self.assertFalse(any(c.startswith("script") for c in self.h.calls()))

    def test_script_failure_rolls_back_to_previous_module_file(self):
        a = self.k.set(str(self.h.image("a.png")), "первые")
        prev = a["path"]
        self.h.advance(3)
        self.h.flag("script_fail", prev)          # падает на новом, с прежним работает
        with self.assertRaisesRegex(WallError, "вернула прежние") as cm:
            self.k.set(str(self.h.image("b.png")), "не выйдет")
        self.assertIn("pywal", str(cm.exception))
        self.assertEqual(self.h.screen(), prev)
        self.assertIn(f"awww img {prev} --transition-type grow --transition-pos center "
                      "--transition-duration 1", self.h.calls())
        self.assertEqual(self.h.script_calls()[-1], [prev])
        last = self.hist()["entries"][-1]
        self.assertEqual(last["result"], "failed")
        self.assertTrue(last["removed"])
        self.assertEqual([p.name for p in self.h.lib.iterdir()], [Path(prev).name])
        self.assertEqual(len(core.change_times(self.hist())), 1)  # неудача — не смена

    def test_first_change_failure_keeps_screen_and_never_runs_script_without_file(self):
        """Первая смена, прежних обоев модуля нет: откат не идёт ни на хозяйские обои, ни на
        случайные; скрипт звали ровно один раз — с новым файлом."""
        self.h.flag("script_fail", "")            # падает на любом файле
        with self.assertRaisesRegex(WallError, "остались прежние") as cm:
            self.k.set(str(self.h.image()), "не выйдет")
        self.assertIn("откат: прежние обои (aaa-owner.jpg) не из библиотеки модуля", str(cm.exception))
        calls = self.h.script_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0]), 1)
        self.assertTrue(calls[0][0].startswith(str(self.h.lib) + "/"))
        self.assertEqual(self.h.no_arg_calls(), [])
        self.assertFalse(any(c.startswith("awww img") for c in self.h.calls()))
        self.assertEqual(self.h.screen(), str(self.h.owner_wall))
        self.assertEqual(list(self.h.lib.iterdir()), [])
        self.assertEqual(self.hist()["entries"][-1]["result"], "failed")

    def test_first_change_failure_with_unknown_screen(self):
        """awww не ответил до смены: прежних не знаю — тоже без отката и без скрипта без файла."""
        self.h.flag("script_fail", "")
        real_query = self.k.query_safe
        calls = {"n": 0}

        def query_once_down(env):
            calls["n"] += 1
            return {} if calls["n"] == 1 else real_query(env)
        self.k.query_safe = query_once_down
        with self.assertRaisesRegex(WallError, "прежних обоев модуля нет"):
            self.k.set(str(self.h.image()), "не выйдет")
        self.assertEqual(len(self.h.script_calls()), 1)
        self.assertEqual(self.h.no_arg_calls(), [])
        self.assertEqual(self.h.screen(), str(self.h.owner_wall))

    def test_failure_after_owner_change_restores_nothing_foreign(self):
        """Модуль ставил A, потом хозяин сам поставил свои O. Сбой новой смены не возвращает O
        (хозяйские) и не подсовывает старые A вместо выбора хозяина — экран остаётся с O."""
        a = self.k.set(str(self.h.image("a.png")), "мои")
        self.h.advance(3)
        other = self.h.walls / "owner-o.jpg"
        other.write_bytes(b"\xff\xd8\xff0")
        (self.h.fake / "screen").write_text(str(other))
        self.assertEqual(self.k.observe(), {"owner": "owner-o.jpg"})
        self.h.advance(3)
        self.h.flag("script_fail", "")
        with self.assertRaisesRegex(WallError, "остались прежние"):
            self.k.set(str(self.h.image("b.png")), "сбой")
        args = [c[0] for c in self.h.script_calls()]
        self.assertNotIn(str(other), args)
        self.assertNotIn(a["path"], args[1:])      # первый вызов — сама смена A
        self.assertEqual(len(args), 2)
        self.assertEqual(self.h.screen(), str(other))

    def test_screen_not_updated_rolls_back(self):
        self.h.flag("script_noop")
        with self.assertRaises(WallError):
            self.k.set(str(self.h.image()), "awww молчит")
        self.assertEqual(self.hist()["entries"][-1]["error"], "на экране не те обои")

    def test_script_timeout(self):
        (self.h.state).mkdir(parents=True, exist_ok=True)
        (self.h.state / "config.json").write_text(json.dumps({"script_timeout_sec": 1}))
        self.h.flag("script_sleep")
        t0 = time.monotonic()
        with self.assertRaisesRegex(WallError, "124"):
            self.k.set(str(self.h.image()), "долго")
        self.assertLess(time.monotonic() - t0, 20)

    def test_upscale(self):
        e = self.k.set(str(self.h.image(w=1536, h=864)), "маленькая")
        self.assertEqual(e["upscaled"], [2560, 1440])
        self.assertEqual(e["size"], [1536, 864])
        data = Path(e["path"]).read_bytes()
        self.assertEqual(struct.unpack(">II", data[16:24]), (2560, 1440))
        self.assertEqual(len(list(self.h.lib.iterdir())), 1)

    def test_upscale_failure_uses_original(self):
        self.h.flag("upscale_fail")
        e = self.k.set(str(self.h.image(w=1536, h=864)), "маленькая")
        self.assertEqual(e["result"], "ok")
        self.assertIsNone(e["upscaled"])
        self.assertEqual(struct.unpack(">II", Path(e["path"]).read_bytes()[16:24]), (1536, 864))
        self.assertTrue(any("ставлю оригинал" in s for s in e["steps"]))

    def test_upscale_off(self):
        (self.h.state).mkdir(parents=True, exist_ok=True)
        (self.h.state / "config.json").write_text(json.dumps({"upscale": False}))
        e = self.k.set(str(self.h.image(w=1536, h=864)), "маленькая")
        self.assertIsNone(e["upscaled"])

    def test_limits_and_recording(self):
        self.k.set(str(self.h.image("a.png")), "первые")
        with self.assertRaisesRegex(WallError, r"меньше 2 ч.*Можно с 14:00"):
            self.k.set(str(self.h.image("b.png")), "вторые")
        self.h.advance(2)
        self.h.recording = True
        with self.assertRaisesRegex(WallError, "запись экрана"):
            self.k.set(str(self.h.image("b.png")), "вторые", force=True)
        self.h.recording = False
        self.k.set(str(self.h.image("b.png")), "вторые")
        self.h.advance(2)
        self.k.set(str(self.h.image("c.png")), "третьи")
        self.h.advance(2)
        with self.assertRaisesRegex(WallError, "лимит"):
            self.k.set(str(self.h.image("d.png")), "четвёртые", force=True)
        self.h.clock.t = ts(2026, 11, 17, 2, 0)
        with self.assertRaisesRegex(WallError, "тихие часы.*force"):
            self.k.set(str(self.h.image("d.png")), "ночные")

    def test_busy_lock(self):
        with self.k.store.lock():
            with self.assertRaisesRegex(WallError, "другая операция"):
                self.k.set(str(self.h.image()), "параллельно")


class GuardTest(KeeperCase):
    """Единственная точка запуска wallpaper.sh / awww img пропускает только файлы модуля."""

    def test_no_random_entry_point(self):
        self.assertFalse(hasattr(core.Keeper, "random"))
        src = Path(core.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("self.paths.script)"), 1)    # argv скрипта строится в одном месте

    def test_script_refuses_without_file_or_foreign_file(self):
        env = core.session_env(dict(self.h.env))
        cfg = self.k.store.config()
        a = self.k.set(str(self.h.image("a.png")), "мои")
        st = self.k.store.load()
        n0 = len(self.h.script_calls())
        foreign_named = self.h.lib / "20200101-0000-owner.png"   # имя как у модуля, но не его
        foreign_named.write_bytes(png_bytes(2560, 1440))
        link = self.h.lib / "20200101-0001-link.png"
        link.symlink_to(a["path"])
        for bad in (None, "", "  ", "relative.png", str(self.h.owner_wall), str(foreign_named),
                    str(link), str(self.h.lib / "20261116-1200-nope.png"), str(self.h.lib)):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(WallError, "отказ"):
                    self.k._script(env, cfg, st, bad)
                with self.assertRaisesRegex(WallError, "отказ"):
                    self.k._awww_img(env, st, bad)
        self.assertEqual(len(self.h.script_calls()), n0)          # ничего не запускалось
        self.assertFalse(any(c.startswith("awww img") for c in self.h.calls()))
        rc, _ = self.k._script(env, cfg, st, a["path"])           # свой файл — можно
        self.assertEqual(rc, 0)
        self.assertEqual(self.h.script_calls()[-1], [a["path"]])


class ObserveTest(KeeperCase):
    def test_baseline_owner_change_and_defer(self):
        self.assertEqual(self.k.observe(), {"baseline": "aaa-owner.jpg"})
        self.assertIsNone(self.k.observe())
        other = self.h.walls / "bbb.jpg"
        other.write_bytes(b"x")
        (self.h.fake / "screen").write_text(str(other))
        self.assertEqual(self.k.observe(), {"owner": "bbb.jpg"})
        h = self.hist()
        self.assertEqual(h["entries"][-1]["kind"], "owner")
        self.assertFalse(h["entries"][-1]["in_library"])
        self.assertEqual(core.change_times(h), [])                  # не моя смена
        with self.assertRaisesRegex(WallError, "хозяин сам менял"):
            self.k.set(str(self.h.image()), "сразу после")
        self.h.advance(3)
        self.assertEqual(self.k.set(str(self.h.image()), "через 3 ч")["result"], "ok")
        self.assertIsNone(self.k.observe())

    def test_owner_random_hits_module_file(self):
        e = self.k.set(str(self.h.image("a.png")), "мои")
        self.h.advance(3)
        e2 = self.k.set(str(self.h.image("b.png")), "мои вторые")
        (self.h.fake / "screen").write_text(e["path"])           # хозяин случайно выбрал мой файл
        self.assertEqual(self.k.observe(), {"owner": Path(e["path"]).name})
        last = self.hist()["entries"][-1]
        self.assertTrue(last["in_library"] and last["module_file"])
        self.assertNotEqual(e2["path"], self.hist()["expected"])

    def test_pending_confirmed_and_stale(self):
        self.k.observe()
        st = self.k.store.load()
        lib_file = self.h.lib / "20261116-1200-x.png"
        self.h.lib.mkdir(parents=True)
        lib_file.write_bytes(png_bytes(2560, 1440))
        self.k._new_entry(st, "set", path=str(lib_file), file=lib_file.name, result="pending")
        self.k._new_entry(st, "set", path=str(self.h.lib / "20261116-1100-y.png"), result="pending")
        st["entries"][-1]["t"] -= 3600
        self.k.store.save(st)
        (self.h.fake / "screen").write_text(str(lib_file))
        self.assertEqual(self.k.observe(), {"confirmed": lib_file.name})
        ents = self.hist()["entries"]
        self.assertEqual(ents[-2]["result"], "ok")
        self.assertEqual(ents[-1]["result"], "failed")

    def test_awww_down_is_quiet(self):
        self.h.flag("awww_down")
        self.assertIsNone(self.k.observe())


class RevertRateTest(KeeperCase):
    def three(self):
        out = []
        for i, name in enumerate(("a", "b", "c")):
            out.append(self.k.set(str(self.h.image(f"{name}.png")), f"обои {name}"))
            self.h.advance(3)
        self.h.advance(24)
        return out

    def owner_sets(self, path: Path) -> None:
        (self.h.fake / "screen").write_text(str(path))
        self.assertEqual(self.k.observe(), {"owner": path.name})
        self.h.advance(3)

    def test_revert(self):
        a, b, c = self.three()
        e = self.k.revert(1)
        self.assertEqual(e["path"], b["path"])
        self.assertEqual(self.h.screen(), b["path"])
        self.h.advance(3)                             # полночь — тихие часы, хозяин сам попросил
        e = self.k.revert(1, force=True)              # с b назад — c (последняя смена кроме текущей)
        self.assertEqual(e["path"], c["path"])
        self.h.advance(3)
        with self.assertRaisesRegex(WallError, "назад вернуться нельзя"):
            self.k.revert(5)
        self.assertTrue(all(len(x) == 1 for x in self.h.script_calls()))

    def test_revert_skips_missing_files(self):
        a, b, c = self.three()
        os.unlink(b["path"])
        e = self.k.revert(1)
        self.assertEqual(e["path"], a["path"])

    def test_revert_never_returns_owner_wallpapers(self):
        a, b, c = self.three()
        owner_o = self.h.walls / "owner-o.jpg"
        owner_o.write_bytes(b"\xff\xd8\xff0")
        owner_in_lib = self.h.lib / "20200101-0000-owner-made.png"     # хозяин положил в библиотеку
        owner_in_lib.write_bytes(png_bytes(2560, 1440))
        self.owner_sets(owner_o)
        self.owner_sets(owner_in_lib)
        got = []
        for _ in range(4):
            got.append(self.k.revert(1, force=True)["path"])
            self.h.advance(9)
        self.assertEqual(got[0], c["path"])            # с хозяйских — на мои последние
        self.assertTrue(set(got) <= {a["path"], b["path"], c["path"]})
        args = {x[0] for x in self.h.script_calls()}
        self.assertNotIn(str(owner_o), args)
        self.assertNotIn(str(owner_in_lib), args)

    def test_revert_without_own_history_is_clear_refusal(self):
        with self.assertRaisesRegex(WallError, "откатывать не на что"):
            self.k.revert(1)
        self.k.observe()
        other = self.h.walls / "bbb.jpg"
        other.write_bytes(b"x")
        self.owner_sets(other)                          # в истории только смены хозяина
        with self.assertRaisesRegex(WallError, "откатывать не на что.*хозяина"):
            self.k.revert(1, force=True)
        self.assertEqual(self.h.script_calls(), [])

    def test_revert_refuses_when_files_are_gone(self):
        a = self.k.set(str(self.h.image("a.png")), "a")
        self.h.advance(3)
        self.k.set(str(self.h.image("b.png")), "b")
        self.h.advance(3)
        os.unlink(a["path"])
        n0 = len(self.h.script_calls())
        with self.assertRaisesRegex(WallError, "откатывать не на что"):
            self.k.revert(1)
        self.assertEqual(len(self.h.script_calls()), n0)

    def test_legacy_random_entries_count_but_are_never_restored(self):
        """Старые записи random версии 1.0.0 (живая история хозяина) не ломают загрузку,
        считаются в лимитах и не становятся целью отката."""
        self.h.state.mkdir(parents=True, exist_ok=True)
        (self.h.state / "config.json").write_text(json.dumps({"max_per_day": 10, "max_per_24h": 10}))
        a = self.k.set(str(self.h.image("a.png")), "a")
        self.h.advance(3)
        st = self.k.store.load()
        fake_lib = self.h.lib / "20200101-0000-random-hit.png"
        fake_lib.write_bytes(png_bytes(2560, 1440))
        for path in (str(self.h.owner_wall), str(fake_lib)):
            self.k._new_entry(st, "random", path=path, file=os.path.basename(path), result="ok")
            self.h.advance(0.01)
        st["expected"] = str(fake_lib)
        self.k.store.save(st)
        (self.h.fake / "screen").write_text(str(fake_lib))
        self.assertEqual(len(core.change_times(self.k.store.load())), 3)
        self.h.advance(3)
        e = self.k.revert(1)
        self.assertEqual(e["path"], a["path"])
        self.h.advance(3)
        with self.assertRaisesRegex(WallError, "откатывать не на что"):
            self.k.revert(1, force=True)

    def test_rate(self):
        a = self.k.set(str(self.h.image("a.png")), "a")
        r = self.k.rate("like", "понравился красный плащ")
        self.assertEqual((r["rating"], r["removed"]), ("like", False))
        self.assertEqual(self.hist()["entries"][-1]["rating_note"], "понравился красный плащ")
        r = self.k.rate("dislike")
        self.assertTrue(r["removed"])
        self.assertFalse(os.path.exists(a["path"]))
        with self.assertRaisesRegex(WallError, "like или dislike"):
            self.k.rate("meh")

    def test_dislike_never_deletes_owner_file(self):
        r = self.k.rate("dislike")
        self.assertFalse(r["removed"])
        self.assertTrue(self.h.owner_wall.exists())
        self.assertEqual(self.hist()["entries"][-1]["kind"], "observed")


class CleanupTest(KeeperCase):
    def make(self, n, start):
        made = []
        for i in range(n):
            self.h.clock.t = start + i * 86400
            made.append(self.k.set(str(self.h.image(f"p{i}.png")), f"день {i}")["path"])
        return made

    def test_old_files_removed_with_protection(self):
        start = ts(2026, 9, 1, 12)
        made = self.make(10, start)
        foreign = self.h.lib / "owner-put-it-here.png"
        foreign.write_bytes(b"x")
        old_owner_named = self.h.lib / "20200101-0000-not-mine.png"
        old_owner_named.write_bytes(b"x")
        st = self.k.store.load()
        for e in st["entries"]:
            if e.get("path") == made[1]:
                e["rating"] = "like"
        self.k.store.save(st)
        self.h.clock.t = start + 45 * 86400            # первые ~6 старше 30 дней
        self.k.cleanup()
        exists = [os.path.exists(p) for p in made]
        self.assertFalse(exists[0])                   # старый, без like
        self.assertTrue(exists[1])                    # like
        self.assertFalse(exists[2])
        self.assertTrue(all(exists[5:]))              # последние 5 и свежие
        self.assertTrue(foreign.exists() and old_owner_named.exists())   # не мои — не трогаю
        self.assertTrue(self.h.owner_wall.exists())

    def test_caps(self):
        (self.h.state).mkdir(parents=True, exist_ok=True)
        (self.h.state / "config.json").write_text(json.dumps({"max_files": 6}))
        made = self.make(9, ts(2026, 11, 1, 12))
        self.k.cleanup()
        left = sorted(p.name for p in self.h.lib.iterdir())
        self.assertEqual(len(left), 6)
        self.assertFalse(os.path.exists(made[0]))
        self.assertTrue(os.path.exists(made[-1]))

    def test_stale_temp_removed(self):
        self.h.lib.mkdir(parents=True)
        t = self.h.lib / ".wk-abc.part"
        t.write_bytes(b"x")
        os.utime(t, (self.h.clock.t - 7200, self.h.clock.t - 7200))
        self.k.cleanup()
        self.assertFalse(t.exists())


class StateTest(KeeperCase):
    def test_config_migration(self):
        self.h.state.mkdir(parents=True)
        (self.h.state / "config.json").write_text(json.dumps({"max_per_day": 2, "min_ratio": "x",
                                                              "upscale": 1, "quiet_end": "25:00"}))
        cfg = self.k.store.config()
        self.assertEqual(cfg["max_per_day"], 2)
        self.assertEqual(cfg["min_ratio"], DEFAULTS["min_ratio"])
        self.assertEqual(cfg["upscale"], True)
        self.assertEqual(cfg["quiet_end"], "07:00")
        on_disk = json.loads((self.h.state / "config.json").read_text())
        self.assertEqual(on_disk["max_per_day"], 2)
        self.assertIn("keep_days", on_disk)

    def test_corrupt_history_is_set_aside(self):
        self.h.state.mkdir(parents=True)
        (self.h.state / "history.json").write_text("{не json")
        st = self.k.store.load()
        self.assertEqual(st["entries"], [])
        self.assertTrue(any(p.name.startswith("history.json.bad-") for p in self.h.state.iterdir()))

    def test_status_and_list(self):
        self.k.set(str(self.h.image()), "статус", tags=["t"])
        s = self.k.status()
        self.assertEqual(s["changes_today"], 1)
        self.assertFalse(s["can_change_now"])
        self.assertEqual(s["next_allowed"], "14:00")
        self.assertEqual(set(s["now_on_screen"]), {"eDP-1", "HDMI-A-2", "DP-2"})
        self.assertFalse(s["due"])
        self.assertEqual(s["recent"][0]["why"], "статус")
        self.assertEqual(len(self.k.listing(20)), 1)


@unittest.skipUnless(shutil.which("magick"), "нет ImageMagick")
class RealMagickTest(unittest.TestCase):
    """Разбор вывода настоящего magick (без экрана: только identify и статистика)."""

    def setUp(self):
        self.h = Home()
        self.h.paths.magick = "magick"
        self.env = dict(os.environ)

    def tearDown(self):
        self.h.cleanup()

    def mk(self, name, *args):
        p = self.h.dir / name
        subprocess.run(["nice", "-n", "19", "magick", *args, f"PNG:{p}"], check=True, timeout=60)
        return p

    def test_inspect(self):
        k = self.h.keeper
        good = self.mk("good.part", "-size", "1600x900", "plasma:fractal")
        info = k.inspect(good, "png", DEFAULTS, self.env)
        self.assertEqual((info["width"], info["height"]), (1600, 900))
        self.assertGreater(info["stddev"], 0.02)
        flat = self.mk("flat.part", "-size", "1600x900", "xc:#203040")
        with self.assertRaisesRegex(WallError, "однотонная"):
            k.inspect(flat, "png", DEFAULTS, self.env)
        broken = self.h.dir / "broken.part"
        broken.write_bytes(good.read_bytes()[:3000])
        with self.assertRaisesRegex(WallError, "битая"):
            k.inspect(broken, "png", DEFAULTS, self.env)


if __name__ == "__main__":
    unittest.main()
