"""Проверка горячей памяти программой (memlint) и задание сна с уборкой."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

from heather import memlint, prompts

TODAY = date(2026, 11, 19)


class LintTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.mem = self.home / "memory"
        (self.mem / "cold").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def lint(self, **files):
        for name, text in files.items():
            (self.mem / name.replace("_", "-") ).with_suffix(".md").write_text(text, "utf-8")
        return memlint.lint(self.mem, self.home, TODAY, {"initiative_limit": 20})

    def test_clean_memory_is_quiet(self):
        (self.mem / "cold" / "x.md").write_text("подробности", "utf-8")
        self.assertEqual(self.lint(
            lessons="# Уроки\n\n- Он ушёл → не пишу (19.11). Подробности в `memory/cold/x.md`.\n",
            now="## Ожидания\n\n- [ты сказал] 19.11.2026: завтра 20.11 в 10:00 реклама.\n",
            open="## В работе\n\n- [ты сказал] 18.11.2026: проверить ползунки.\n"), [])

    def test_over_budget(self):
        notes = self.lint(now="- строка\n" * 200)
        self.assertTrue(any("now.md" in n and "лимите 900" in n for n in notes), notes)

    def test_long_record(self):
        notes = self.lint(lessons="- Голос: " + "проба тегов, " * 60 + "\n")
        self.assertTrue(any("лимит 450" in n for n in notes), notes)

    def test_missing_file_reference(self):
        notes = self.lint(us="- Живая речь (`memory/speech-style.md`).\n")
        self.assertTrue(any("speech-style.md" in n and "нет" in n for n in notes), notes)

    def test_cold_reference_relative_to_memory(self):
        (self.mem / "cold" / "about.md").write_text("x", "utf-8")
        self.assertEqual(self.lint(us="- Подробности в cold/about.md.\n"), [])

    def test_stale_now_and_open(self):
        notes = self.lint(
            now="## Ожидания\n- Таймер: 16.11 в 14:40 удалить пост.\n- Реклама 21.11 в 11:00.\n",
            open="## В работе\n- [ты сказал] 10.11.2026: таймер t11.\n"
                 "## Ждём его\n- [ты сказал] 10.11.2026: цифры по стенду.\n"
                 "## Закрыто\n- 09.11.2026: сделано.\n")
        self.assertEqual(sum("now.md" in n for n in notes), 1, notes)
        self.assertEqual(sum("open.md" in n for n in notes), 1, notes)   # только «в работе»

    def test_numbers_that_disagree_with_settings(self):
        notes = self.lint(lessons="- Пишу первой: лимит 12 в сутки.\n"
                                  "- Поиски: лимит 3 в сутки у модуля.\n"
                                  "- Архив: таймаут копирования 2700 с.\n")
        self.assertEqual(sum("лимит 12" in n for n in notes), 1, notes)
        self.assertFalse(any("лимит 3" in n for n in notes), notes)
        self.assertFalse(any("2700" in n for n in notes), notes)


class SleepTaskTest(unittest.TestCase):
    def test_task_formats_with_and_without_findings(self):
        base = dict(date="2026-11-19", since="утро", until="вечер", raw="…",
                    budget=memlint.budget_text(), line_max=memlint.LINE_MAX)
        clean = prompts.SLEEP_TASK.format(lint="", **base)
        self.assertIn("lessons.md — 6500", clean)
        self.assertNotIn("Программа проверила", clean)
        lint = prompts.SLEEP_LINT.format(items="   - now.md: дата прошла").rstrip("\n")
        dirty = prompts.SLEEP_TASK.format(lint=lint, **base)
        self.assertIn("now.md: дата прошла", dirty)
        self.assertIn("7. Что за день", dirty)


class DayRawTest(unittest.TestCase):
    def test_long_day_keeps_morning(self):
        import time
        from heather.store import Store
        from tests.fakecore import make_core
        with tempfile.TemporaryDirectory() as d:
            core = make_core(store=Store(Path(d) / "h.db"))
            t0 = time.time() - 50000
            core.store.add_message("user", "УТРЕННЕЕ СЛОВО", ts=t0)
            for i in range(120):
                core.store.add_message("heather", "длинный ответ " * 110, ts=t0 + 10 + i)
            raw = core._day_raw(t0 - 1, limit=60_000)
            self.assertLessEqual(len(raw), 60_000)
            self.assertIn("УТРЕННЕЕ СЛОВО", raw)          # раньше начало дня отрезалось
            short = core._day_raw(t0 - 1, limit=10_000_000)
            self.assertIn("длинный ответ " * 100, short)  # короткий день — без ужатия


if __name__ == "__main__":
    unittest.main()
