"""The 16 December 2026 draw was held on 17 December (issue #18)."""

import csv
import datetime
from pathlib import Path
import unittest

from draw_dates import get_draw_dates


REPO_ROOT = Path(__file__).resolve().parents[1]


class December2026ShiftTests(unittest.TestCase):
    def test_draw_is_requested_on_the_day_it_was_held(self):
        self.assertEqual(
            get_draw_dates("2026-12-02", "2026-12-31"), [datetime.date(2026, 12, 17)]
        )
        self.assertEqual(get_draw_dates("2026-12-02", "2026-12-16"), [])

    def test_result_is_saved_under_the_day_it_was_held(self):
        with (REPO_ROOT / "lottery_results.csv").open(encoding="utf-8", newline="") as handle:
            rows = {row["date"]: row for row in csv.DictReader(handle)}
        self.assertNotIn("2026-12-16", rows)
        self.assertEqual(rows["2026-12-17"]["first"], "605203")


if __name__ == "__main__":
    unittest.main()
