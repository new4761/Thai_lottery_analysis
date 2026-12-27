import datetime
from pathlib import Path
import re
import unittest

from draw_dates import get_draw_dates

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "run_lottery_job.yml"


class SyncScheduleTests(unittest.TestCase):
    def test_every_draw_has_a_scheduled_run_within_two_days_after_draw_day(self):
        crons = re.findall(r"cron: '(\S+) (\S+) (\S+) \* \*'", WORKFLOW.read_text(encoding="utf-8"))
        self.assertEqual(len(crons), 1)
        minute, hour, days = crons[0]
        self.assertEqual((minute, hour), ("0", "8"))  # 15:00 in Thailand, on the same calendar day.
        run_days = {int(day) for day in days.split(",")}

        # A run on the draw day itself can be too early, so it does not count.
        for draw in get_draw_dates("2026-12-17", "2027-12-31"):
            with self.subTest(draw=draw.isoformat()):
                later = {(draw + datetime.timedelta(days=n)).day for n in (1, 2)}
                self.assertTrue(later & run_days)


if __name__ == "__main__":
    unittest.main()
