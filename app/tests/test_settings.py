"""Окно настроек: снимок для окна и применение изменений (settings.py)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heather import config, modules, settings
from tests.fakecore import make_core

MANIFEST = {
    "name": "demo", "title": "Демо-модуль", "version": "1.0.0", "description": "x",
    "permissions": ["read_system"], "sensor": ["python3", "sensor.py"],
    "test": ["python3", "-m", "unittest", "-q"],
    "settings": [
        {"key": "daily_max", "file": "config.json", "title": "Поисков в сутки",
         "about": "Сколько раз в день.", "type": "int", "min": 0, "max": 20, "step": 1,
         "unit": "в сутки", "default": 3, "also": ["rolling_max"]},
        {"key": "quiet_start", "file": "state/config.json", "title": "Тихие часы",
         "about": "С какого времени.", "type": "time", "default": "00:00"},
        {"key": "evil", "file": "../../outside.json", "title": "Чужой файл", "about": "нельзя",
         "type": "int"},
        {"key": "broken"},
    ],
}


class Sensors:
    def __init__(self):
        self.log = []

    def stop(self, name):
        self.log.append(("stop", name))

    def sync(self):
        self.log.append(("sync",))


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.mods = t / "modules"
        self.mod = self.mods / "demo"
        self.mod.mkdir(parents=True)
        (self.mod / "manifest.json").write_text(json.dumps(MANIFEST), "utf-8")
        (self.mod / "config.json").write_text(json.dumps({"daily_max": 3, "other": "keep"}), "utf-8")
        state = t / "state"
        state.mkdir()
        (state / "modules.json").write_text(json.dumps({"demo": {"enabled": True}}), "utf-8")
        self.patches = [mock.patch.object(config, "MODULES", self.mods),
                        mock.patch.object(config, "PREFS", state / "prefs.json"),
                        mock.patch.object(modules, "STATE_FILE", state / "modules.json")]
        for p in self.patches:
            p.start()
        self.core = make_core(sensors=Sensors(), wl=None)
        self.core.usage_text = lambda: "расход"
        self.core.prefs = config.load_prefs()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def item(self, snap, id_):
        return next(i for g in snap["groups"] for i in g["items"] if i["id"] == id_)

    def test_snapshot_has_plain_descriptions_and_module_settings(self):
        snap = settings.snapshot(self.core)
        self.assertEqual([g["id"] for g in snap["groups"]],
                         ["first", "followup", "auto", "away", "memory", "sound", "modules", "phone"])
        # авторежим: кнопка по умолчанию остаётся, числа — только хозяина (не в PREF_LIMITS)
        ask = self.item(snap, "pref:auto_ask")
        self.assertEqual((ask["value"], ask["type"]), (True, "bool"))
        self.assertEqual(self.item(snap, "pref:auto_per_hour")["value"], 12)
        self.assertEqual(self.item(snap, "pref:auto_max_steps")["value"], 40)
        self.assertFalse([k for k in ("auto_ask", "auto_per_hour", "auto_max_steps",
                                      "auto_pause_minutes")
                          if k in config.PREF_LIMITS])
        self.assertNotIn("pref:auto_searches_per_hour", [i["id"] for g in snap["groups"] for i in g["items"]])
        for g in snap["groups"]:
            for it in g["items"]:
                self.assertTrue(it["title"] and it["about"], it["id"])
        it = self.item(snap, "pref:initiative_limit")
        self.assertEqual((it["value"], it["min"], it["max"], it["default"]), (2, 1, 2, 2))
        mod = [i["id"] for i in next(g for g in snap["groups"] if g["id"] == "modules")["items"]]
        self.assertEqual(mod, ["mod:demo:daily_max", "mod:demo:quiet_start"])   # чужой файл и битая — нет
        self.assertEqual(self.item(snap, "mod:demo:daily_max")["section"], "Демо-модуль")
        self.assertEqual(self.item(snap, "mod:demo:quiet_start")["value"], "00:00")
        self.assertIsNone(snap["phone"])
        self.assertEqual(snap["usage"], "расход")

    def test_every_default_pref_setting_exists(self):
        for spec in settings.PREFS:
            if spec.get("virtual"):               # состояние «на сегодня», а не число из prefs
                continue
            self.assertIn(spec["key"], config.DEFAULT_PREFS, spec["key"])

    def test_pref_is_clamped_saved_and_live(self):
        ok, _ = settings.apply(self.core, "pref:initiative_limit", 999)
        self.assertTrue(ok)
        self.assertEqual(self.core.prefs["initiative_limit"], 2)
        self.assertEqual(config.load_prefs()["initiative_limit"], 2)
        ok, _ = settings.apply(self.core, "pref:inner_gap_hours", "2.5")
        self.assertFalse(ok)
        ok, _ = settings.apply(self.core, "pref:homewatch", False)
        self.assertIs(self.core.prefs["homewatch"], False)

    def test_old_settings_cannot_reenable_idle_work_or_raise_the_cap(self):
        config.PREFS.write_text(json.dumps({"initiative_limit": 20, "followup_per_day": 12,
                                            "inner_per_day": 3, "auto_structured_study": True}))
        prefs = config.load_prefs()
        self.assertEqual((prefs["initiative_limit"], prefs["followup_per_day"]), (2, 2))
        for key in ("inner_per_day", "inner_gap_hours", "auto_structured_study"):
            self.assertNotIn(key, prefs)
            self.assertFalse(settings.apply(self.core, "pref:" + key, True)[0])
        self.assertFalse(self.core._tool_set_pref({"key": "initiative_limit", "value": 20})["ok"])
        self.assertFalse(self.core._tool_set_pref({"key": "inner_per_day", "value": 4})["ok"])

    def test_bad_values_are_refused(self):
        for id_, v in (("pref:initiative_limit", "много"), ("pref:homewatch", 1),
                       ("pref:initiative_limit", True), ("pref:нет_такой", 1),
                       ("mod:demo:quiet_start", "25:99"), ("mod:demo:evil", 5), ("x:y", 1)):
            ok, note = settings.apply(self.core, id_, v)
            self.assertFalse(ok, (id_, v))
            self.assertTrue(note)
        self.assertEqual(self.core.prefs["initiative_limit"], 2)
        self.assertFalse((Path(self.tmp.name) / "outside.json").exists())

    def test_idle_timeouts_follow_the_setting(self):
        calls = []

        class WL:
            def set_idle_timeouts(self, away, deep):
                calls.append((away, deep))
        self.core.wl = WL()
        settings.apply(self.core, "pref:away_minutes", 7)
        self.assertEqual(calls, [(7, self.core.prefs["sleep_idle_hours"])])

    def test_module_setting_written_remembered_and_module_restarted(self):
        ok, note = settings.apply(self.core, "mod:demo:daily_max", 12)
        self.assertTrue(ok, note)
        cfg = json.loads((self.mod / "config.json").read_text())
        self.assertEqual(cfg, {"daily_max": 12, "other": "keep", "rolling_max": 12})
        self.assertEqual(self.core.prefs["module_overrides"], {"demo": {"daily_max": 12}})
        self.assertEqual(self.core.sensors.log, [("stop", "demo"), ("sync",)])
        self.assertTrue(self.core.restart_chat)
        ok, _ = settings.apply(self.core, "mod:demo:quiet_start", "7:30")
        self.assertEqual(json.loads((self.mod / "state" / "config.json").read_text()),
                         {"quiet_start": "07:30"})

    def test_module_update_does_not_reset_owner_choice(self):
        settings.apply(self.core, "mod:demo:daily_max", 12)
        # обновление модуля положило свой config.json
        (self.mod / "config.json").write_text(json.dumps({"daily_max": 3, "new_key": 1}), "utf-8")
        self.assertEqual(settings.reapply(self.core.prefs), 1)
        self.assertEqual(json.loads((self.mod / "config.json").read_text()),
                         {"daily_max": 12, "new_key": 1, "rolling_max": 12})
        self.assertEqual(settings.reapply(self.core.prefs), 0)          # второй раз — нечего

    def test_manifest_validation_of_settings(self):
        good = dict(MANIFEST, settings=MANIFEST["settings"][:2])
        self.assertEqual(modules.validate_manifest(good, "demo", {"read_system"}), [])
        errs = modules.validate_manifest(MANIFEST, "demo", {"read_system"})
        self.assertTrue(any("settings" in e for e in errs))


class HomeWatchSwitchTest(unittest.TestCase):
    def test_setting_turns_home_watch_off(self):
        from heather.homewatch import HomeWatch
        core = make_core()
        home = HomeWatch(core)
        with mock.patch("heather.homewatch.config.DEV", False):
            self.assertFalse(home.enabled)
            core.prefs["homewatch"] = True
            self.assertTrue(home.enabled)
            core.prefs["homewatch"] = False
            self.assertFalse(home.enabled)


if __name__ == "__main__":
    unittest.main()
