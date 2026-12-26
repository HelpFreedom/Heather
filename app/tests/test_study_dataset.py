"""Table evidence and the paired comparison of acquisition methods."""

import json
import unittest
from unittest.mock import AsyncMock, patch

from heather import study_console, study_dataset, study_methods


class DatasetTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_response_is_read_once_and_reused_for_another_check(self):
        url = "https://example.org/catalog.json"
        rows = [["OTHER", "2024-04-02", 0]] * 17 + [["LAST", "2025-12-30", 5]]
        content = json.dumps({"instruments": {"columns": ["code", "date", "value"], "data": rows}}).encode()
        cache = {}
        with patch.object(study_console, "_process", AsyncMock(return_value=(0, content))) as process:
            result = await study_console.inspect_dataset(url, cache=cache, keys=("LAST", "MISSING"),
                                                         fields=("value", "status"), years=("2025", "2026"))
            again = await study_console.inspect_dataset(url, cache=cache, keys=("OTHER",))
        process.assert_awaited_once()
        table = result["tables"][0]
        self.assertEqual(table["rows"], 18)
        self.assertEqual(table["found"], ["last"])
        self.assertEqual(table["missing_from_response"], ["missing"])
        self.assertEqual(table["missing_fields"], ["status"])
        self.assertEqual(table["unobserved_years"], ["2026"])
        self.assertEqual(table["samples"], [["LAST", "2025-12-30", "5"]])
        self.assertTrue(again["reused"])

    def test_dataset_handles_csv_and_rejects_an_html_shell(self):
        result = study_dataset.inspect(b"id;version\nA;4.2\nB;4.3\n", keys=("B",), fields=("version",))
        self.assertEqual(result["tables"][0]["samples"], [["B", "4.3"]])
        self.assertEqual(study_dataset.inspect(b"<html>Loading</html>")["status"], "unsupported_table")

    def test_sparse_json_cannot_amplify_into_an_unbounded_dense_table(self):
        schema = {f"f{i}": i for i in range(128)}
        block = [schema] + [{}] * (study_dataset.MAX_CELLS // len(schema))
        raw = json.dumps({"tiny": [{"id": "A"}], "sparse": block}).encode()
        self.assertLess(len(raw), study_dataset.MAX_BYTES)
        with self.assertRaises(study_dataset.DatasetLimit):
            study_dataset.tables(raw)
        report = study_dataset.inspect(raw)
        self.assertEqual(report["status"], "unsupported_table")
        self.assertIn("меньшая страница", report["reason"])

    def test_row_and_cell_budgets_span_all_tables_and_include_malformed_rows(self):
        with patch.multiple(study_dataset, MAX_ROWS=6, MAX_CELLS=20):
            block = {"columns": ["id", "version"], "data": [["A", "1"]] * 4}
            for data in ({"a": block, "b": block},
                         {"columns": ["id", "version"], "data": [list(range(21))]},
                         [{"version": "3"}] * 7):
                with self.subTest(data=data), self.assertRaises(study_dataset.DatasetLimit):
                    study_dataset.tables(json.dumps(data).encode())
        raw = b'{"rows": [{"x": 1}' + b",{}" * 99_999 + b"]}"
        self.assertLess(len(raw), study_dataset.MAX_BYTES)
        self.assertEqual(study_dataset.inspect(raw)["status"], "unsupported_table")

    def test_mixed_json_records_preserve_exact_keys_and_ignore_metadata_and_invalid_rows(self):
        mixed = {"metadata": {"count": 2}, "modes": ["normal", "extended"],
                 "catalog": [None, {"part": "X", "version": "1.2"}, "invalid",
                             {"part": "B", "version": "3.1"}]}
        report = study_dataset.inspect(json.dumps(mixed).encode(), keys=("B",), fields=("version",))
        self.assertEqual(report["status"], "ok")
        tables = report["tables"]
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0]["rows"], 2)
        self.assertEqual(tables[0]["samples"], [["B", "3.1"]])

    def test_csv_requires_complete_quotes_and_limits_parsed_cells(self):
        for data in (b'code,version\nA,"2.3', b'code,version\nA,"2.3"invalid\n'):
            with self.subTest(data=data):
                self.assertEqual(study_dataset.inspect(data)["status"], "unsupported_table")
        quoted = b'code,description\nA,"first line, second field\nnext line"\n'
        self.assertEqual(study_dataset.tables(quoted)[0][2], [["A", "first line, second field\nnext line"]])
        with patch.object(study_dataset, "MAX_CELLS", 5), self.assertRaises(study_dataset.DatasetLimit):
            study_dataset.tables(b"code,version\nA,2\nB,3\n")

    def test_paired_replay_prefers_one_scan_for_identical_labelled_outcomes(self):
        trial = study_methods.paired_replay()
        self.assertTrue(trial["synthetic"])
        self.assertTrue(trial["prefer_dataset"])
        self.assertEqual(trial["scores"]["dataset"]["correct"], trial["cases"])
        self.assertEqual(trial["scores"]["preview"]["correct"], trial["cases"])
        self.assertLess(trial["scores"]["dataset"]["reads"], trial["scores"]["preview"]["reads"])
