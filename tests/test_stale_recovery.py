"""Offline regressions: overdue data must be able to repair itself; invalid data must not.

The real scripts run in temporary copies of the repository with a fake `requests` module, in the
order used by run_lottery_job.yml. Payloads are synthetic. No network or shared file is touched.
"""

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from draw_dates import get_draw_dates
import query
import query_locker
from tests.test_integrity_regressions import row_to_api_payload, sha256_file
from tests.test_validators import make_valid_draw_row
from validators import DataIntegrityError, validate_freshness

REPO = Path(__file__).parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "run_lottery_job.yml"
RAW, LOOKER = "lottery_results.csv", "lottery_results_looker_ready.csv"
MAX_AGE_DAYS = 60
UNPUBLISHED = {"statusCode": 200, "status": True, "response": None}

# Shadows any installed requests package, because a script's own folder is searched first.
FAKE_REQUESTS = '''
import json, pathlib, time
time.sleep = lambda seconds: None
class RequestException(Exception): pass
class Reply:
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): pass
    def json(self): return self.payload
def post(url, json=None, **kwargs):
    key = "{year}-{month}-{date}".format(**json)
    reply = REPLIES.get(key, REPLIES["default"])
    if reply == "timeout": raise RequestException("timed out")
    return Reply(reply)
REPLIES = json.loads(pathlib.Path(__file__).with_name("replies.json").read_text())
'''


class StaleRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for script in REPO.glob("*.py"):
            shutil.copy(script, self.dir)
        (self.dir / "requests.py").write_text(FAKE_REQUESTS, encoding="utf-8")
        self.today = datetime.date.today()

    def _seed(self, rows):
        (self.dir / RAW).write_bytes(query.serialize_raw_rows(rows).encode("utf-8"))
        query_locker.transform_lottery_data(str(self.dir / RAW), str(self.dir / LOOKER))
        self.before = self._hashes()

    def _seed_overdue_history(self):
        """Save real draws ending at least 90 days ago; the suite needs more than 100."""
        cutoff = (self.today - datetime.timedelta(days=90)).isoformat()
        rows = [row for row in query.read_local_lottery_data(str(REPO / RAW)) if row["date"] <= cutoff]
        self._seed(rows[-110:])
        return rows[-110:]

    def _seed_synthetic(self, days_old):
        """Save about four months of draws, the newest at least days_old days old."""
        newest = self.today - datetime.timedelta(days=days_old)
        dates = get_draw_dates(newest - datetime.timedelta(days=120), newest)
        self._seed([make_valid_draw_row(date.isoformat()) for date in dates])
        return dates[-1]

    def _replies(self, default, dates=(), change=lambda date, payload: payload):
        replies = {d.isoformat(): change(d, row_to_api_payload(make_valid_draw_row(d.isoformat()))) for d in dates}
        (self.dir / "replies.json").write_text(json.dumps({"default": default, **replies}), encoding="utf-8")

    def _hashes(self):
        return sha256_file(self.dir / RAW), sha256_file(self.dir / LOOKER)

    def _run(self, *args):
        result = subprocess.run(
            [sys.executable, *args],
            cwd=str(self.dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"},
        )
        return result.returncode, result.stdout.decode("utf-8")

    def _pre_fetch_suite(self):
        (self.dir / "tests").mkdir()
        shutil.copy(REPO / "tests" / "test_real_data.py", self.dir / "tests")
        return self._run("-m", "unittest", "discover", "-s", "tests")

    def _freshness(self):
        return self._run("validators.py", RAW, "--max-age-days", str(MAX_AGE_DAYS))

    def _assert_fetch_blocked(self):
        code, output = self._run("query.py")
        self.assertNotEqual(code, 0, output)
        self.assertEqual(self._hashes(), self.before)

    def test_overdue_committed_history_passes_the_suite_then_recovers(self):
        rows = self._seed_overdue_history()
        due = get_draw_dates(datetime.date.fromisoformat(rows[-1]["date"]) - datetime.timedelta(days=60), self.today)
        self._replies("timeout", due)
        self.assertEqual(self._freshness()[0], 1)

        for step in (
            self._pre_fetch_suite,
            lambda: self._run("query.py"),
            lambda: self._run("query_locker.py"),
            lambda: self._run("validators.py", RAW, str(len(rows)), "--looker", LOOKER),
            self._freshness,
        ):
            code, output = step()
            self.assertEqual(code, 0, output[-2000:])
        recovered = query.read_local_lottery_data(str(self.dir / RAW))
        self.assertEqual(recovered[: len(rows)], rows)
        self.assertEqual(recovered[-1]["date"], due[-1].isoformat())

    def test_corrupt_overdue_history_still_fails_the_suite_and_the_fetch(self):
        rows = self._seed_overdue_history()
        path = self.dir / RAW
        head, comma, near1 = path.read_bytes().rpartition(b',"')
        path.write_bytes(head + comma + near1.replace(b'"', b"", 1))  # Unclosed quote in the last row.
        self.before = self._hashes()
        self._replies("timeout", get_draw_dates(rows[-1]["date"], self.today))

        code, output = self._pre_fetch_suite()
        self.assertNotEqual(code, 0)
        self.assertIn("Malformed CSV", output)
        self._assert_fetch_blocked()

    def test_failed_or_invalid_replies_change_nothing(self):
        latest = self._seed_synthetic(90)
        due = get_draw_dates(latest + datetime.timedelta(days=1), self.today)

        def drop_a_number(date, payload):
            if date == due[0]:
                payload["response"]["result"]["data"]["fifth"]["number"].pop()
            return payload

        cases = {
            "timeout": ("timeout",),
            "error reply": ({"error": "busy"},),
            "one incomplete draw": ("timeout", due, drop_a_number),
            "one missing reply": ("timeout", due[1:]),
        }
        for name, replies in cases.items():
            with self.subTest(name):
                self._replies(*replies)
                self._assert_fetch_blocked()

    def test_unpublished_replies_leave_overdue_data_visible(self):
        self._seed_synthetic(90)
        self._replies(UNPUBLISHED)
        code, output = self._run("query.py")
        self.assertEqual(code, 0, output)
        self.assertEqual(self._hashes(), self.before)
        code, output = self._freshness()
        self.assertEqual(code, 1)
        self.assertIn("days old", output)

    def test_current_data_passes_without_changes(self):
        self._seed_synthetic(0)
        self._replies(UNPUBLISHED)
        self.assertEqual(self._run("query.py")[0], 0)
        self.assertEqual(self._hashes(), self.before)
        self.assertEqual(self._freshness()[0], 0)


class FreshnessGateTests(unittest.TestCase):
    def test_limit_matches_the_previous_test(self):
        today = datetime.date(2027, 1, 30)
        validate_freshness(datetime.date(2026, 12, 2), MAX_AGE_DAYS, today=today)  # 59 days
        with self.assertRaises(DataIntegrityError) as ctx:
            validate_freshness(datetime.date(2026, 12, 1), MAX_AGE_DAYS, today=today)  # 60 days
        self.assertEqual(ctx.exception.diagnostics[0]["code"], "stale_data")

    def test_workflow_checks_data_before_publishing_and_freshness_last(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        steps = [
            "python -m unittest discover -s tests",
            "python query.py$",
            "run: python query_locker.py",
            'python validators.py lottery_results.csv "$',
            "git commit -m",
            "python update_sheet_from_github.py",
            f"python validators.py lottery_results.csv --max-age-days {MAX_AGE_DAYS}",
        ]
        positions = [text.find(step) for step in steps]
        self.assertNotIn(-1, positions)
        self.assertEqual(positions, sorted(positions))

        # The freshness step must run even when nothing changed, and must be able to fail the job.
        step = re.search(r"      - name: [^\n]*overdue[^\n]*\n(.*?)(?=\n      - name: )", text, re.S).group(1)
        self.assertNotIn("if:", step)
        self.assertNotIn("continue-on-error", step)


if __name__ == "__main__":
    unittest.main()
