import tempfile
from pathlib import Path
import unittest

from core import CalendarError, load_config, parse_date, parse_time


class LocalDefaults(unittest.TestCase):
    def test_empty_workspace(self):
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            data = load_config(folder)
            self.assertEqual([x["key"] for x in data["channels"]], ["channel_a", "channel_b"])
            self.assertEqual(load_config(folder), data)

    def test_dates(self):
        self.assertEqual(parse_date("2032-02-29"), "2032-02-29")
        with self.assertRaises(CalendarError):
            parse_date("2031-02-29")
        with self.assertRaises(CalendarError):
            parse_time("29:22")
