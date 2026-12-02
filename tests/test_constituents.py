import tempfile
import unittest
from datetime import date
from pathlib import Path

from app import constituents


class SnapshotParsingTests(unittest.TestCase):
    def write(self, directory, name, text):
        path = Path(directory) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_csv_snapshot_reads_the_ticker_column(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write(directory, "2025-06-30-spy.csv",
                              "Name,Ticker,Weight\nApple,AAPL,7.1\nCash,-,0.1\n")
            symbols = constituents.parse_snapshot(path)
        self.assertEqual(symbols, {"AAPL"})

    def test_load_snapshots_sorts_and_skips_unusable_files(self):
        with tempfile.TemporaryDirectory() as directory:
            self.write(directory, "2025-09-30-spy.csv", "Ticker\nMSFT\n")
            self.write(directory, "2025-06-30-spy.csv", "Ticker\nAAPL\n")
            self.write(directory, "notes.csv", "Ticker\nIGNORED\n")
            snapshots = constituents.load_snapshots(directory)
        self.assertEqual([item[0] for item in snapshots],
                         [date(2025, 6, 30), date(2025, 9, 30)])
        self.assertEqual(snapshots[0][1], {"AAPL"})

    def test_missing_directory_raises(self):
        with self.assertRaises(ValueError):
            constituents.load_snapshots("/nonexistent/constituents")

    def test_membership_applies_each_snapshot_from_its_date(self):
        snapshots = [(date(2025, 6, 30), {"AAPL", "MSFT"}),
                     (date(2025, 9, 30), {"AAPL"})]
        sessions = [date(2025, 6, 2), date(2025, 7, 1), date(2025, 9, 30),
                    date(2025, 10, 1)]
        allowed = constituents.membership_by_session(snapshots, sessions)
        self.assertNotIn(date(2025, 6, 2), allowed)      # before the first snapshot
        self.assertEqual(allowed[date(2025, 7, 1)], {"AAPL", "MSFT"})
        self.assertEqual(allowed[date(2025, 10, 1)], {"AAPL"})

    def test_empty_snapshot_list_yields_no_membership(self):
        self.assertEqual(constituents.membership_by_session([], [date(2025, 6, 2)]), {})


if __name__ == "__main__":
    unittest.main()
