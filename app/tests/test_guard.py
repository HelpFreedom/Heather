"""Локальные тесты правил доступа к файлам и настройкам."""

import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from heather import config


def load_guard():
    spec = importlib.util.spec_from_file_location("heather_guard", config.GUARD)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


class GuardCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load_guard()
        cls.home = cls.g.HOME

    def verdict(self, cmd: str, cwd: Path | None = None) -> str:
        """«разрешено» либо причина отказа (код выхода 2)."""
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                self.g.check_bash(cmd, cwd or self.home)
        except SystemExit as e:
            self.assertEqual(e.code, 2, f"сторож упал, а не отказал: {err.getvalue()[-200:]}")
            return err.getvalue().strip()
        return ""

    def assert_denied(self, cmd: str, cwd: Path | None = None) -> None:
        with self.subTest(command=cmd):
            why = self.verdict(cmd, cwd)
            self.assertTrue(why, "должно быть запрещено")

    def assert_allowed(self, cmd: str, cwd: Path | None = None) -> None:
        with self.subTest(command=cmd):
            self.assertEqual(self.verdict(cmd, cwd), "")


class FirefoxLaunch(GuardCase):
    def test_direct_commands_require_the_normal_consent_route(self):
        for cmd in ("firefox", "/usr/bin/firefox https://example.org", "xdg-open https://example.org",
                    "systemd-run --user firefox", "gio open https://example.org"):
            self.assert_denied(cmd)
        self.assert_allowed("echo firefox")
        self.assert_allowed("bash -c 'curl https://example.org'")


class ExternalModules(GuardCase):
    def test_registered_only_outside_chat(self):
        self.assert_denied("../bin/heather-module install tmp/demo")
        self.assert_denied("python3 -I ../bin/heather-module install tmp/demo")
        self.assert_allowed("cat modules/demo/manifest.json")


class KeyHelper(GuardCase):
    def test_helper_is_not_run_by_command(self):
        h = Path(config.APP / "heather" / "ai_key.py")
        for cmd in (f"python3 {h}", f"{h}", f"exec {h}", f"cp {h} /tmp/k",
                    "python3 ../app/heather/ai_key.py", "exec ../app/heather/ai_key.py",
                    "cd ..; exec app/heather/ai_key.py", "bash -c '../app/heather/ai_key.py'"):
            self.assert_denied(cmd)

    def test_helper_is_not_reached_through_a_wildcard(self):
        for cmd in ("exec ../app/heather/ai_k*.py", "python3 ../app/heather/ai_k*.py",
                    "cat ../app/heather/ai_k*.py",
                    "python3 -c \"print(open(glob.glob('../app/heather/ai_k*.py')[0]))\""):
            self.assert_denied(cmd)

    def test_other_daemon_code_stays_readable(self):
        # ей можно читать код демона по имени и списком — он не секрет
        for cmd in ("cat ../app/heather/guard.py", "ls ../app/heather/m*.py", "cat ../app/heather/brain.py"):
            self.assert_allowed(cmd)

    def read(self, path: str) -> str:
        ev = {"tool_name": "Read", "tool_input": {"file_path": path}, "cwd": str(self.home)}
        err = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(ev))), contextlib.redirect_stderr(err):
            try:
                self.g.main()
            except SystemExit as e:
                self.assertEqual(e.code, 2)
                return err.getvalue().strip()
        return ""

    def test_helper_and_owner_settings_are_not_read(self):
        u = self.g.USER_HOME
        for p in (str(config.APP / "heather" / "ai_key.py"),
                  str(u / ".claude" / "settings.json"), str(u / ".claude" / "settings.local.json"),
                  str(u / ".claude" / ".credentials.json"), str(config.ROOT / "config" / "secrets.env")):
            with self.subTest(path=p):
                self.assertTrue(self.read(p), "должно быть запрещено")

    def test_her_own_settings_stay_readable(self):
        self.assertEqual(self.read(str(self.home / ".claude" / "settings.json")), "")


class OwnerSettings(GuardCase):
    def test_owner_settings_are_not_catted(self):
        for cmd in ("cat ~/.claude/settings.json", "head -c 99 ~/.claude/settings.local.json",
                    "cat /home/demo/.claude/settings.json", "cat ~/.claude/settings*",
                    "cat ~/.claude/./settings.json", "cat ~/.claude/proj/../../settings.json",
                    "cat ~/.claude/s*", "cat ~/.claude/*", "cat ~/.claude/.*", "cat ~/.claude/*/",
                    "cat $HOME/.claude/*", "grep -r TOKEN ~/.claude/*"):
            self.assert_denied(cmd)

    def test_her_session_logs_stay_readable(self):
        logs = "~/.claude/projects/-home-demo-workspace-Heather-heather/*.jsonl"
        for cmd in (f"cat {logs}", "ls ~/.claude/c*", "ls ~/.claude/projects/"):
            self.assert_allowed(cmd)


class WildcardsOverSecrets(GuardCase):
    def test_work_account_and_profile_boundaries_with_literal_prints(self):
        for cmd in ("echo '[skip] a/b'", """printf '%s' "[skip] a/b" """):
            self.assert_allowed(cmd)
        for cmd in ("cat state/work-*/entries*", "cat state-dev/work-*/entries*",
                    "cd state; cat work-*/entries*", "cat ~/.config/mozil*/fire*",
                    "echo state/work-*/*", """echo "$(cat state/work-*/*)" """,
                    "printf '%s' state/work-*/*"):
            self.assert_denied(cmd)

    def test_config_folder_of_the_project(self):
        for cmd in ("cat ../config/*", "cat ../config/*.json", "cat ../config/*.env", "ls ../config/*",
                    'cat "../config/*"', "cat ../co*", "cat ../config/x/../../config/*.env",
                    f"cat {config.ROOT}/config/*", "grep -c ключ ../config/*",
                    "python3 -c \"import glob; print(glob.glob('../config/*'))\""):
            self.assert_denied(cmd)

    def test_home_and_wide_descents(self):
        for cmd in ("cat ../*/*", "grep -r токен ../*", "tar czf /tmp/a.tgz ../*/*", "cat ~/*",
                    "cp -r ~/* /tmp/x/", "cat ~/.ssh/id_*", "cd .. && cat *", "ls ../*/"):
            self.assert_denied(cmd)

    def test_her_everyday_commands_stay_allowed(self):
        for cmd in ("ls modules/*/manifest.json", "cat modules/*/config.json", "cat memory/cold/*.md",
                    "ls diary/2026-11-2*.md", 'grep -n "привет" memory/*.md', "cat ../README.md",
                    "ls ../*.md", "cat ../*.md", "echo *", "cat *", "cd .. && cat *.md",
                    "sed -n '1,5p' diary/2026-11-[1]2.md", "cat ../ui/app.js", "ls ../ui/*.js",
                    "grep -rn foo ../ui/*.js", "cat memory/now.md", "git log --oneline -5", "ls -la",
                    'python3 -m unittest discover -s tests -p "test_*.py"', 'echo "[skip] a/b"',
                    "cat ../config/claude-backend.json", "cat ../config/listen.json",
                    "git log --oneline -- \"memory/*.md\"", "ls -la ~/workspace/demo/*",
                    "cd /tmp && ls x*", "jq -c .env ../config/claude-backend.json", "date +%Y/%m/*",
                    "ls --hide=* ..", "export X=$(ls ../app/heather/b*.py)", 'echo "a[b" memory/*'):
            self.assert_allowed(cmd)

    def test_secrets_of_a_moved_home(self):
        """Папки секретов берутся из реального списка, а не зашиты в проверку."""
        g = self.g
        fake = Path("/home/reader")
        secrets = [fake / ".keys", fake / ".config" / "bot" / "token.json", fake / "x" / ".env"]
        with mock.patch.object(g, "SECRET_DIRS", secrets), \
                mock.patch.object(g, "resolve", lambda p, cwd: (fake / p).resolve()):
            self.assertTrue(self.verdict("cat .keys/*"))
            self.assertTrue(self.verdict("cat .config/bot/*"))
            self.assertTrue(self.verdict("ls .config/*/"))
            self.assertTrue(self.verdict("cat x/.e*"))
            self.assertEqual(self.verdict("cat .config/other/*"), "")
            self.assertEqual(self.verdict("cat y/*"), "")


class Robustness(GuardCase):
    def test_broken_check_does_not_break_commands(self):
        """Новая проверка не должна уронить хук: любая её ошибка — команда проходит дальше
        по прежним правилам (отказ — только через deny)."""
        with mock.patch.object(self.g, "resolve", side_effect=OSError("внезапно")):
            self.assertEqual(self.verdict("cat modules/*/manifest.json"), "")
            self.assert_denied("cat ../config/secrets.env")      # прежняя проверка на месте

    def test_wildcard_without_secrets_is_untouched(self):
        self.assertIsNone(self.g.check_glob("memory/cold/*.md", self.home))
        self.assertIsNone(self.g.check_glob("*.py", self.home))
        self.assertIsNone(self.g.check_glob("plain.txt", self.home))


if __name__ == "__main__":
    unittest.main()
