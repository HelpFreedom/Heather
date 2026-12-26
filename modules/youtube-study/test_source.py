import json
import unittest
from subprocess import CompletedProcess
from unittest import mock

import source


VIDEO_ID = "aBcDeFgH123"
TRACK = """WEBVTT

00:00:04.000 --> 00:00:06.000
<c>Приём</c> &amp; тест

00:00:06.000 --> 00:00:08.000
Приём &amp; тест на двух кадрах

00:00:09.000 --> 00:00:10.000
А здесь только выводы.
"""


class ProviderTest(unittest.TestCase):
    def test_search_passes_query_as_one_argument_and_filters_ids(self):
        results = [dict(id=VIDEO_ID, title="Проверка урока"), dict(id="../escape")]
        output = json.dumps(results).encode()
        with mock.patch.object(source.subprocess, "run", return_value=CompletedProcess(
                args=[], returncode=0, stdout=output)) as run:
            clips = source.search("сравнение --exec")
        self.assertEqual([item["id"] for item in clips], [VIDEO_ID])
        argv = run.call_args.args[0]
        self.assertEqual(argv[-2:], ["--", "ytsearch5:сравнение --exec"])
        for flag in ("--ignore-config", "--no-plugin-dirs", "--no-cookies-from-browser",
                     "--no-remote-components"):
            self.assertIn(flag, argv)
        self.assertNotIn("HEATHER_SOCKET", run.call_args.kwargs["env"])

    def test_no_results_requires_an_explicit_empty_playlist(self):
        with mock.patch.object(source.subprocess, "run", return_value=CompletedProcess(
                args=[], returncode=0, stdout=b"[]")):
            self.assertEqual(source.search("пример"), [])
        with mock.patch.object(source.subprocess, "run", return_value=CompletedProcess(
                args=[], returncode=0, stdout=b"")):
            with self.assertRaises(ValueError):
                source.search("пример")

    def test_rolling_captions_keep_the_timestamp_of_new_text(self):
        self.assertEqual(source.vtt(TRACK), "[00:00:04] Приём & тест\n"
                         "[00:00:06] на двух кадрах\n[00:00:09] А здесь только выводы.")

    def test_author_track_precedes_automatic_and_files_are_temporary(self):
        target = []

        def download(argv, cwd, timeout):
            self.assertIn("--skip-download", argv)
            self.assertIn("--write-auto-subs", argv)
            target.append(cwd)
            (cwd / f"{VIDEO_ID}.ru.vtt").write_text("WEBVTT", encoding="utf-8")
            (cwd / f"{VIDEO_ID}.en.vtt").write_text(TRACK, encoding="utf-8")
            return [{"id": VIDEO_ID, "title": "Урок", "subtitles": {"en": []},
                     "upload_date": "20240809"}]

        with mock.patch.object(source, "run", side_effect=download) as run:
            self.assertEqual(source.captions("../bad", []), {})
            run.assert_not_called()
            result = source.captions(VIDEO_ID, [])
        self.assertEqual(result["language"], "en")
        self.assertFalse(result["automatic"])
        self.assertEqual(result["date"], "2024-08-09")
        self.assertIn("[00:00:04]", result["text"])
        self.assertFalse(target[0].exists())
