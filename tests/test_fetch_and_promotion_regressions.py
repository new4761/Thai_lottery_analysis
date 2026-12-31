"""Offline regressions for lost draws and replaced-file permissions (issue #19 review).

Every payload is synthetic and every file lives in a temporary directory. The unpublished
envelopes below are assumptions about the GLO API, not recorded responses.
"""

import datetime
import functools
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import atomic_files
import query
import query_locker
from tests.test_integrity_regressions import (
    OfflineNetworkGuardMixin,
    row_to_api_payload,
    sha256_file,
    write_raw_csv,
)
from tests.test_validators import make_valid_draw_row
from validators import DataIntegrityError

D = datetime.date
TODAY = D(2026, 12, 10)
OCT_16, NOV_1, NOV_16, DEC_1 = D(2026, 10, 16), D(2026, 11, 1), D(2026, 11, 16), D(2026, 12, 1)

UNPUBLISHED = {
    "response status, null result": {"statusCode": 200, "response": {"status": True, "result": None}},
    "top-level status, null response": {"statusCode": 200, "status": True, "response": None},
    "matching date, null data": {
        "statusCode": 200,
        "response": {"status": True, "result": {"date": "2026-11-01", "data": None}},
    },
    "matching date, empty prizes": {
        "statusCode": 200,
        "response": {"status": True, "result": {"date": "2026-11-01", "data": {"first": {"number": []}}}},
    },
}

NOT_UNPUBLISHED = {
    "empty object": {},
    "error only": {"error": "internal error"},
    "null response only": {"response": None},
    "no status flag": {"statusCode": 200, "response": None},
    "no status code": {"response": {"status": True, "result": None}},
    "status false": {"statusCode": 200, "response": {"status": False, "result": None}},
    "top-level status false": {"statusCode": 200, "status": False, "response": None},
    "conflicting status": {"statusCode": 200, "status": False, "response": {"status": True, "result": None}},
    "status as text": {"statusCode": 200, "status": "true", "response": None},
    "status code 500": {"statusCode": 500, "status": True, "response": None},
    "status code null": {"statusCode": None, "status": True, "response": None},
    "error beside success": {"statusCode": 200, "status": True, "error": "timeout", "response": None},
    "nested error": {"statusCode": 200, "response": {"status": True, "errors": ["x"], "result": None}},
    "response key absent": {"statusCode": 200, "status": True},
    "result key absent": {"statusCode": 200, "response": {"status": True}},
    "data key absent": {"statusCode": 200, "response": {"status": True, "result": {"date": "2026-11-01"}}},
    "error with dated empty data": {
        "error": "x",
        "response": {"status": False, "result": {"date": "2026-11-01", "data": {}}},
    },
    "not an object": [],
}


def draw(date):
    return make_valid_draw_row(date.isoformat())


# Every scheduled draw inside the lookback window before the first pending date.
HISTORY = [draw(date) for date in (D(2026, 9, 1), D(2026, 9, 16), D(2026, 10, 1), OCT_16)]


def fake_requests(post):
    return SimpleNamespace(post=post, RequestException=OSError)


def http_reply(payload):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)


class UnpublishedClassificationTests(OfflineNetworkGuardMixin, unittest.TestCase):
    def _fetch(self, post):
        post = mock.Mock(side_effect=post)
        with mock.patch.object(query, "requests", fake_requests(post)), mock.patch.object(query.time, "sleep"):
            try:
                return query.fetch_lottery_result(NOV_1), post.call_count
            except DataIntegrityError as err:
                return err, post.call_count

    def test_recognised_envelopes_are_unpublished_without_retry(self):
        for name, payload in UNPUBLISHED.items():
            with self.subTest(name):
                self.assertTrue(query.is_unpublished_draw_response(payload, NOV_1))
                self.assertEqual(self._fetch(lambda *a, **k: http_reply(payload)), (None, 1))

    def test_error_replies_are_retried_then_raised(self):
        for name, payload in NOT_UNPUBLISHED.items():
            with self.subTest(name):
                self.assertFalse(query.is_unpublished_draw_response(payload, NOV_1))
                result, attempts = self._fetch(lambda *a, **k: http_reply(payload))
                self.assertIsInstance(result, DataIntegrityError)
                self.assertEqual(attempts, query.REQUEST_RETRIES)

    def test_transport_and_decoding_failures_are_raised_not_none(self):
        def broken_json(*args, **kwargs):
            return SimpleNamespace(raise_for_status=lambda: None, json=mock.Mock(side_effect=ValueError("not JSON")))

        for name, post in {"timeout": OSError("timed out"), "bad JSON": broken_json}.items():
            with self.subTest(name):
                side_effect = post if callable(post) else [post] * query.REQUEST_RETRIES
                result, attempts = self._fetch(side_effect)
                self.assertIsInstance(result, DataIntegrityError)
                self.assertEqual(result.diagnostics[0]["code"], "fetch_failed")
                self.assertEqual(result.diagnostics[0]["date"], "2026-11-01")
                self.assertEqual(attempts, query.REQUEST_RETRIES)

    def test_error_then_valid_reply_recovers(self):
        good = row_to_api_payload(draw(NOV_1))
        result, attempts = self._fetch([http_reply({}), http_reply(good)])
        self.assertEqual((result, attempts), (good, 2))


class LostDrawTests(OfflineNetworkGuardMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = os.path.join(tmp.name, "raw.csv")

    def _sync(self, replies, *, today=TODAY, **kwargs):
        """Run a full collect and save with one synthetic reply per date; return requested dates."""
        requested = []

        def post(url, json, **_):
            date = D(int(json["year"]), int(json["month"]), int(json["date"]))
            if date not in requested:
                requested.append(date)
            reply = replies[date]
            if isinstance(reply, Exception):
                raise reply
            return http_reply(reply)

        self.requested = requested
        # fetch_lottery_result() checks for future draws against the real clock; pin it to today.
        inspect = functools.partial(query.inspect_lottery_response, today=today)
        with mock.patch.object(query, "requests", fake_requests(post)), mock.patch.object(
            query.time, "sleep"
        ), mock.patch.object(query, "inspect_lottery_response", inspect):
            rows = query.collect_all_data(filename=self.raw, today=today, sleep_seconds=0, **kwargs)
            query.save_to_csv(rows, filename=self.raw, today=today)
        return requested

    def _dates(self):
        return [row["date"] for row in query.read_local_lottery_data(self.raw)]

    def test_failed_date_blocks_later_draws_and_is_requested_again(self):
        good = {date: row_to_api_payload(draw(date)) for date in (NOV_1, NOV_16, DEC_1)}
        for name, failure in {"error reply": {"error": "x"}, "timeout": OSError("timed out")}.items():
            with self.subTest(name):
                write_raw_csv(self.raw, HISTORY)
                before = sha256_file(self.raw)
                with self.assertRaises(DataIntegrityError) as ctx:
                    self._sync({**good, NOV_1: failure})
                # The remaining dates are still checked, so one run reports every problem.
                self.assertEqual(self.requested, [NOV_1, NOV_16, DEC_1])
                self.assertEqual({d["date"] for d in ctx.exception.diagnostics}, {"2026-11-01"})
                self.assertEqual(sha256_file(self.raw), before)

                self.assertEqual(self._sync(good), [NOV_1, NOV_16, DEC_1])
                self.assertEqual(self._dates()[-3:], ["2026-11-01", "2026-11-16", "2026-12-01"])

    def test_unpublished_gap_is_requested_again_after_later_draw_is_saved(self):
        write_raw_csv(self.raw, HISTORY)
        replies = {
            NOV_1: UNPUBLISHED["response status, null result"],
            NOV_16: row_to_api_payload(draw(NOV_16)),
            DEC_1: row_to_api_payload(draw(DEC_1)),
        }
        self._sync(replies)
        self.assertNotIn("2026-11-01", self._dates())

        replies[NOV_1] = row_to_api_payload(draw(NOV_1))
        self.assertEqual(self._sync(replies), [NOV_1])
        self.assertEqual(self._dates()[-3:], ["2026-11-01", "2026-11-16", "2026-12-01"])

    def test_manual_range_recovers_gap_older_than_lookback_without_overwrite(self):
        gap = D(2026, 3, 16)
        write_raw_csv(self.raw, [draw(D(2026, 3, 1)), draw(D(2026, 4, 1)), draw(DEC_1)])
        requested = self._sync(
            {gap: row_to_api_payload(draw(gap))}, start_date=D(2026, 3, 1), end_date=D(2026, 4, 1)
        )
        self.assertEqual(requested, [gap])
        self.assertIn("2026-03-16", self._dates())

    def test_known_shift_is_not_treated_as_a_gap(self):
        known = {D(2023, 12, 1), D(2023, 12, 16), D(2023, 12, 30), D(2024, 1, 16), D(2024, 2, 1), D(2024, 2, 16)}
        # The window opens between the shifted and the original date.
        with mock.patch.object(query, "RECOVERY_LOOKBACK_DAYS", 47):
            pending = query.get_pending_draw_dates(D(2024, 2, 16), D(2024, 3, 1), known_dates=known)
        self.assertEqual(pending, [D(2024, 3, 1)])

    def test_january_2027_sync_requests_only_the_shifted_dates(self):
        jan_2, today = D(2027, 1, 2), D(2027, 1, 3)
        write_raw_csv(self.raw, [draw(date) for date in (NOV_1, NOV_16, DEC_1, D(2026, 12, 17))])
        before = sha256_file(self.raw)
        with self.assertRaises(DataIntegrityError):
            self._sync({jan_2: {"error": "x"}}, today=today)
        self.assertEqual(self.requested, [jan_2])
        self.assertEqual(sha256_file(self.raw), before)

        self.assertEqual(self._sync({jan_2: row_to_api_payload(draw(jan_2))}, today=today), [jan_2])
        self.assertEqual(self._dates()[-1], "2027-01-02")
        self.assertEqual(self._sync({}, today=today), [])

        jan_17, feb_1 = D(2027, 1, 17), D(2027, 2, 1)
        replies = {date: row_to_api_payload(draw(date)) for date in (jan_17, feb_1)}
        self.assertEqual(self._sync(replies, today=D(2027, 2, 3)), [jan_17, feb_1])
        self.assertEqual(self._dates()[-2:], ["2027-01-17", "2027-02-01"])

    def test_late_january_17_result_is_saved_by_the_next_day_run(self):
        jan_17 = D(2027, 1, 17)
        complete = row_to_api_payload(draw(jan_17))
        partial = row_to_api_payload(draw(jan_17))
        partial["response"]["result"]["data"]["fifth"]["number"].pop()
        write_raw_csv(self.raw, [draw(date) for date in (DEC_1, D(2026, 12, 17), D(2027, 1, 2))])
        before = sha256_file(self.raw)

        # 17 January, while the draw is still running: nothing incomplete is saved.
        self.assertEqual(self._sync({jan_17: UNPUBLISHED["top-level status, null response"]}, today=jan_17), [jan_17])
        self.assertEqual(sha256_file(self.raw), before)
        for reply in (partial, {"error": "busy"}):
            with self.assertRaises(DataIntegrityError):
                self._sync({jan_17: reply}, today=jan_17)
            self.assertEqual(sha256_file(self.raw), before)

        # 18 January: the draw is saved, and a repeated run asks for nothing and changes nothing.
        self.assertEqual(self._sync({jan_17: complete}, today=D(2027, 1, 18)), [jan_17])
        self.assertEqual(self._dates()[-1], "2027-01-17")
        saved = sha256_file(self.raw)
        self.assertEqual(self._sync({}, today=D(2027, 1, 18)), [])
        self.assertEqual(sha256_file(self.raw), saved)

    def test_manual_range_may_start_on_the_shifted_date(self):
        for actual in (D(2027, 1, 2), D(2027, 1, 17)):
            with self.subTest(actual=actual):
                write_raw_csv(self.raw, [draw(DEC_1)])
                replies = {actual: row_to_api_payload(draw(actual))}
                self.assertEqual(self._sync(replies, today=actual, start_date=actual), [actual])
                # Without an overwrite, the original date does not cause a second request.
                original = actual - datetime.timedelta(days=1)
                self.assertEqual(self._sync({}, today=actual, start_date=original), [])
                self.assertEqual(
                    self._sync(replies, today=actual, start_date=actual, overwrite_existing=True), [actual]
                )

    def test_manual_range_ending_on_the_original_date_requests_no_draw(self):
        for original in (D(2027, 1, 1), D(2027, 1, 16)):
            with self.subTest(original=original):
                write_raw_csv(self.raw, [draw(DEC_1)])
                before = sha256_file(self.raw)
                self.assertEqual(self._sync({}, today=original, start_date=original, end_date=original), [])
                self.assertEqual(sha256_file(self.raw), before)

    def test_missing_january_2_is_requested_while_inside_the_lookback(self):
        jan_2, jan_17, feb_1, feb_16 = D(2027, 1, 2), D(2027, 1, 17), D(2027, 2, 1), D(2027, 2, 16)
        # The lookback from 16 February opens exactly on 2 January.
        self.assertEqual(feb_16 - datetime.timedelta(days=query.RECOVERY_LOOKBACK_DAYS), jan_2)
        write_raw_csv(self.raw, [draw(date) for date in (DEC_1, jan_17, feb_1, feb_16)])
        self.assertEqual(self._sync({jan_2: row_to_api_payload(draw(jan_2))}, today=D(2027, 2, 17)), [jan_2])


class ReplacedFileModeTests(OfflineNetworkGuardMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.raw, self.looker = self.dir / "raw.csv", self.dir / "looker.csv"
        self.old, self.new = [draw(NOV_1)], [draw(NOV_1), draw(NOV_16)]
        self.addCleanup(os.umask, os.umask(0o022))

    def _mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def _seed(self, mode):
        write_raw_csv(self.raw, self.old)
        query_locker.transform_lottery_data(str(self.raw), str(self.looker), today=TODAY)
        self.raw.chmod(mode)
        self.looker.chmod(mode)

    def test_replacement_keeps_each_existing_mode(self):
        for mode in (0o644, 0o664, 0o640, 0o600):
            for joint in (False, True):
                with self.subTest(mode=oct(mode), joint=joint):
                    self._seed(mode)
                    before = sha256_file(self.raw), sha256_file(self.looker)
                    if joint:
                        query.promote_lottery_outputs(self.new, str(self.raw), str(self.looker), today=TODAY)
                    else:
                        query.save_to_csv(self.new, str(self.raw), today=TODAY)
                        query_locker.transform_lottery_data(str(self.raw), str(self.looker), today=TODAY)
                    self.assertNotEqual(sha256_file(self.raw), before[0])
                    self.assertNotEqual(sha256_file(self.looker), before[1])
                    self.assertEqual((self._mode(self.raw), self._mode(self.looker)), (mode, mode))
                    self.assertEqual(sorted(os.listdir(self.dir)), ["looker.csv", "raw.csv"])

    def test_new_files_follow_umask(self):
        for umask, expected in ((0o022, 0o644), (0o027, 0o640)):
            with self.subTest(umask=oct(umask)):
                os.umask(umask)
                for path in (self.raw, self.looker):
                    if path.exists():
                        path.unlink()
                query.promote_lottery_outputs(self.new, str(self.raw), str(self.looker), today=TODAY)
                self.assertEqual((self._mode(self.raw), self._mode(self.looker)), (expected, expected))

    def test_symlinked_output_updates_the_real_file(self):
        self._seed(0o644)
        real = self.dir / "real.csv"
        self.raw.rename(real)
        self.raw.symlink_to(real)
        query.save_to_csv(self.new, str(self.raw), today=TODAY)
        self.assertTrue(self.raw.is_symlink())
        self.assertEqual(len(query.read_local_lottery_data(str(real))), 2)
        self.assertEqual(self._mode(real), 0o644)

    def test_staged_copy_is_never_more_open_than_the_target(self):
        self._seed(0o600)
        staged = atomic_files.write_staged_copy(self.raw, "x")
        self.assertEqual(self._mode(Path(staged)), 0o600)

    def test_failed_staging_leaves_target_and_no_temp_file(self):
        self._seed(0o644)
        before = sha256_file(self.raw)
        with mock.patch.object(atomic_files.os, "chmod", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                query.save_to_csv(self.new, str(self.raw), today=TODAY)
        self.assertEqual(sha256_file(self.raw), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["looker.csv", "raw.csv"])


if __name__ == "__main__":
    unittest.main()
