"""Воспроизводимые локальные проверки на размеченной выборке."""

import unittest
from unittest.mock import patch

from heather import study_measurement


class StudyMeasurementTest(unittest.IsolatedAsyncioTestCase):
    async def test_paraphrases_use_the_same_bounded_annotated_sample(self):
        first = await study_measurement.measure("paraphrase")
        self.assertEqual(await study_measurement.measure("paraphrase"), first)
        self.assertEqual(first["criterion"], study_measurement.PROFILES["paraphrase"].criterion)
        self.assertEqual(first["dataset"]["split"], "holdout")
        self.assertEqual(first["dataset"]["cases"], study_measurement.MAX_QUERIES)
        self.assertEqual(len(first["dataset"]["sample_sha256"]), 64)
        for result in first["comparison"].values():
            self.assertEqual(result["queries"], first["dataset"]["cases"])
            self.assertEqual(result["absent_queries"], 0)
            self.assertGreaterEqual(result["missed"], 0)
            self.assertLessEqual(result["missed"], result["queries"])
        self.assertIn("без моделей смыслового поиска", first["caveat"])
        self.assertEqual(first["followup_profile"], "entities")
        self.assertIn("версией или датой", first["followup_gap"])

    async def test_exact_scope_reports_mismatches_and_misses(self):
        result = await study_measurement.measure("entities")
        for variant in ("A", "B"):
            observed = result["comparison"][variant]
            label = study_measurement.VARIANTS[variant]
            self.assertIn(f"{label.lower()} — {observed['wrong_scope']}", result["finding"].lower())
            self.assertIn(f"{label.lower()} — {observed['missed']}", result["finding"].lower())
        self.assertEqual(result["followup_profile"], "abstention")

    async def test_missing_answer_reports_nonempty_hits_without_recall_claim(self):
        result = await study_measurement.measure("abstention")
        self.assertEqual(result["dataset"]["name"], "challenge_corpus")
        self.assertEqual(result["followup_profile"], "")
        for observed in result["comparison"].values():
            self.assertEqual(observed["absent_queries"], observed["queries"])
            self.assertIsNone(observed["recall_at_5"])
            self.assertGreaterEqual(observed["false_when_absent"], 0)
            self.assertLessEqual(observed["false_when_absent"], observed["queries"])

    async def test_unknown_profile_is_rejected_before_building_a_corpus(self):
        with patch.object(study_measurement, "corpus") as corpus:
            with self.assertRaisesRegex(ValueError, "Неизвестный профиль"):
                await study_measurement.measure("live")
        corpus.assert_not_called()
