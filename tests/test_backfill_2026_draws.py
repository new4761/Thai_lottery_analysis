"""Regression tests for the 2026 January shifted draws backfill (issue #18)."""

import csv
import datetime
from pathlib import Path
import unittest

from draw_dates import get_draw_dates
from validators import validate_csv_integrity, validate_looker_csv


REPO_ROOT = Path(__file__).resolve().parents[1]
RAW_CSV = REPO_ROOT / "lottery_results.csv"
LOOKER_CSV = REPO_ROOT / "lottery_results_looker_ready.csv"


class January2026BackfillTests(unittest.TestCase):
    def test_january_2026_shifted_draw_schedule(self):
        self.assertEqual(
            get_draw_dates("2026-01-01", "2026-01-31"),
            [datetime.date(2026, 1, 2), datetime.date(2026, 1, 17)],
        )
        self.assertEqual(get_draw_dates("2026-01-01", "2026-01-01"), [])
        self.assertEqual(get_draw_dates("2026-01-02", "2026-01-02"), [datetime.date(2026, 1, 2)])
        self.assertEqual(get_draw_dates("2026-01-16", "2026-01-16"), [])
        self.assertEqual(get_draw_dates("2026-01-17", "2026-01-17"), [datetime.date(2026, 1, 17)])

    def test_january_2026_draws_present_in_raw_and_looker_csv(self):
        with RAW_CSV.open("r", encoding="utf-8", newline="") as handle:
            rows = {row["date"]: row for row in csv.DictReader(handle)}

        self.assertNotIn("2026-01-01", rows)
        self.assertNotIn("2026-01-16", rows)
        self.assertIn("2026-01-02", rows)
        self.assertIn("2026-01-17", rows)
        self.assertIn("2026-12-01", rows)

        self.assertEqual(rows["2026-01-02"]["first"], "837706")
        self.assertEqual(rows["2026-01-02"]["last2"], "16")
        self.assertEqual(rows["2026-01-17"]["first"], "878972")
        self.assertEqual(rows["2026-01-17"]["last2"], "02")

        looker_counts = {"2026-01-02": 0, "2026-01-17": 0}
        jan17_last2 = []
        with LOOKER_CSV.open("r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                if row["date"] in looker_counts:
                    looker_counts[row["date"]] += 1
                    if row["date"] == "2026-01-17" and row["prize_type"] == "last2":
                        jan17_last2.append(row["number"])

        self.assertEqual(looker_counts, {"2026-01-02": 173, "2026-01-17": 173})
        self.assertEqual(jan17_last2, ["02"])

    def test_backfilled_dataset_passes_strict_validators_and_parity(self):
        info = validate_csv_integrity(str(RAW_CSV), previous_row_count=367)
        self.assertEqual(info["row_count"], 369)
        looker_info = validate_looker_csv(str(LOOKER_CSV), raw_csv_path=str(RAW_CSV))
        self.assertEqual(looker_info["unique_dates"], 369)
        self.assertEqual(
            looker_info["parity"]["raw_record_count"],
            looker_info["parity"]["looker_record_count"],
        )


if __name__ == "__main__":
    unittest.main()
