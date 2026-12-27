"""
Focused offline fixture regressions for Thai lottery data integrity (Issue #19).

Uses authoritative local historical draws from lottery_results.csv (read-only) to test:
- Draw identity validation (missing/wrong/non-ISO/future API dates vs clean unpublished draws)
- Per-era prize completeness (pre-2015-09-01 vs post-2015-09-01) and near1 adjacency
- Leading-zero preservation and strict rejection of wrong categories, counts, widths, and conversion errors
- Multiset preservation (including legitimate duplicate 5th-prize draw 2019-08-01 '354809' x2)
- Raw-to-Looker multiset parity before promotion
- Existing valid row preservation on rejected replacements
- Exact SHA-256 hash preservation of BOTH raw and Looker outputs after rejection
- Distinguishing unchanged legacy anomalies from new or changed rows
- Strict offline execution with network sockets blocked
"""

from collections import Counter
import csv
import datetime
import hashlib
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

import query
import query_locker
from validators import (
    DataIntegrityError,
    FIELD_NAMES,
    POST_2015_ERA_START,
    PRIZE_ORDER,
    validate_csv_integrity,
    validate_looker_csv,
    validate_raw_looker_parity,
)


REPO_ROOT = Path(__file__).parent.parent
COMMITTED_RAW_CSV = REPO_ROOT / "lottery_results.csv"
FIXED_TODAY = datetime.date(2026, 12, 27)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_authoritative_draws(target_dates):
    wanted = set(target_dates)
    found = {}
    with open(COMMITTED_RAW_CSV, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if row["date"] in wanted:
                found[row["date"]] = dict(row)
    missing = wanted - set(found.keys())
    if missing:
        raise AssertionError(f"Missing authoritative fixture dates in local CSV: {sorted(missing)}")
    return found


def row_to_api_payload(row, *, override_date=None, omit_date=False, include_empty_last3f=False):
    data = {}
    for prize in PRIZE_ORDER:
        cell = (row.get(prize) or "").strip()
        if not cell:
            if include_empty_last3f or prize != "last3f":
                data[prize] = {"number": []}
            continue
        entries = [{"round": idx, "value": val.strip()} for idx, val in enumerate(cell.split(","))]
        data[prize] = {"number": entries}

    result = {"data": data}
    if not omit_date:
        result["date"] = override_date if override_date is not None else row["date"]

    return {
        "statusCode": 200,
        "statusMessage": "SUCCESS",
        "response": {
            "status": True,
            "result": result,
        },
    }


def write_raw_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELD_NAMES)
        writer.writeheader()
        writer.writerows(rows)


def _blocked_network(*args, **kwargs):
    raise RuntimeError("Network access is strictly blocked during offline integrity tests")


class _BlockedSocket(socket.socket):
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Network access is strictly blocked during offline integrity tests")


class OfflineNetworkGuardMixin:
    """Blocks any outbound socket creation or connection for the duration of each test."""

    def setUp(self):
        super().setUp()
        self._socket_patch = mock.patch.object(socket, "socket", _BlockedSocket)
        self._conn_patch = mock.patch.object(socket, "create_connection", side_effect=_blocked_network)
        self._socket_patch.start()
        self._conn_patch.start()

    def tearDown(self):
        self._conn_patch.stop()
        self._socket_patch.stop()
        super().tearDown()


class DrawIdentityAndApiValidationTests(OfflineNetworkGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = load_authoritative_draws(
            [
                "2015-08-16",  # Last pre-2015 era draw (last3f=0, last3b=4)
                "2015-09-01",  # First post-2015 era draw (last3f=2, last3b=2)
                "2019-08-01",  # Legitimate duplicate 5th-prize '354809' x2
                "2026-08-16",  # Leading-zero first prize '004615' and near1 '004614,004616'
                "2026-12-01",  # Latest committed draw
            ]
        )

    def test_accepts_authoritative_pre_and_post_2015_era_payloads(self):
        pre_row = self.fixtures["2015-08-16"]
        pre_payload = row_to_api_payload(pre_row, include_empty_last3f=False)
        extracted_pre = query.extract_lottery_data(
            pre_payload,
            expected_date=datetime.date(2015, 8, 16),
            today=FIXED_TODAY,
        )
        self.assertEqual(extracted_pre["last3f"], "")
        self.assertEqual(len(extracted_pre["last3b"].split(",")), 4)
        self.assertEqual(extracted_pre, {k: pre_row[k] for k in PRIZE_ORDER})

        post_row = self.fixtures["2015-09-01"]
        post_payload = row_to_api_payload(post_row)
        extracted_post = query.extract_lottery_data(
            post_payload,
            expected_date=datetime.date(2015, 9, 1),
            today=FIXED_TODAY,
        )
        self.assertEqual(len(extracted_post["last3f"].split(",")), 2)
        self.assertEqual(len(extracted_post["last3b"].split(",")), 2)
        self.assertEqual(extracted_post, {k: post_row[k] for k in PRIZE_ORDER})

    def test_rejects_missing_or_mismatched_draw_date_identity(self):
        post_row = self.fixtures["2026-12-01"]

        missing_date_payload = row_to_api_payload(post_row, omit_date=True)
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                missing_date_payload,
                expected_date=datetime.date(2026, 12, 1),
                today=FIXED_TODAY,
            )
        self.assertEqual(ctx.exception.diagnostics[0]["code"], "missing_date")

        wrong_date_payload = row_to_api_payload(post_row, override_date="2026-11-16")
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                wrong_date_payload,
                expected_date=datetime.date(2026, 12, 1),
                today=FIXED_TODAY,
            )
        self.assertEqual(ctx.exception.diagnostics[0]["code"], "draw_identity_mismatch")

        bad_format_payload = row_to_api_payload(post_row, override_date="01-12-2026")
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                bad_format_payload,
                expected_date=datetime.date(2026, 12, 1),
                today=FIXED_TODAY,
            )
        self.assertEqual(ctx.exception.diagnostics[0]["code"], "invalid_date")

        # Even empty data with a mismatched or missing date must NOT be treated as unpublished
        empty_wrong_date = {
            "statusCode": 200,
            "response": {"status": True, "result": {"date": "2026-11-16", "data": {}}},
        }
        self.assertFalse(
            query.is_unpublished_draw_response(empty_wrong_date, expected_date=datetime.date(2026, 12, 1))
        )

        # Clean unpublished response (result=None) is recognized safely
        unpublished = {"statusCode": 200, "response": {"status": True, "result": None}}
        self.assertTrue(
            query.is_unpublished_draw_response(unpublished, expected_date=datetime.date(2026, 12, 16))
        )

    def test_rejects_era_rule_violations(self):
        # Pre-2015 with populated last3f must be rejected
        pre_row = self.fixtures["2015-08-16"]
        bad_pre = row_to_api_payload(pre_row)
        bad_pre["response"]["result"]["data"]["last3f"] = {
            "number": [{"value": "123"}, {"value": "456"}]
        }
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                bad_pre,
                expected_date=datetime.date(2015, 8, 16),
                today=FIXED_TODAY,
            )
        codes = {d["code"] for d in ctx.exception.diagnostics}
        self.assertIn("unexpected_category_for_era", codes)

        # Pre-2015 with only 2 last3b values (instead of 4) must be rejected
        bad_pre_last3b = row_to_api_payload(pre_row)
        bad_pre_last3b["response"]["result"]["data"]["last3b"]["number"] = (
            bad_pre_last3b["response"]["result"]["data"]["last3b"]["number"][:2]
        )
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                bad_pre_last3b,
                expected_date=datetime.date(2015, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("invalid_count", {d["code"] for d in ctx.exception.diagnostics})

        # Post-2015 missing last3f must be rejected
        post_row = self.fixtures["2015-09-01"]
        bad_post = row_to_api_payload(post_row)
        del bad_post["response"]["result"]["data"]["last3f"]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                bad_post,
                expected_date=POST_2015_ERA_START,
                today=FIXED_TODAY,
            )
        self.assertIn("missing_category", {d["code"] for d in ctx.exception.diagnostics})

        # Unknown category in API payload must be rejected
        unknown_cat = row_to_api_payload(post_row)
        unknown_cat["response"]["result"]["data"]["sixth"] = {"number": [{"value": "123456"}]}
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                unknown_cat,
                expected_date=POST_2015_ERA_START,
                today=FIXED_TODAY,
            )
        self.assertIn("unknown_category", {d["code"] for d in ctx.exception.diagnostics})

    def test_preserves_leading_zeros_and_rejects_width_and_conversion_errors(self):
        lz_row = self.fixtures["2026-08-16"]
        valid_payload = row_to_api_payload(lz_row)
        extracted = query.extract_lottery_data(
            valid_payload,
            expected_date=datetime.date(2026, 8, 16),
            today=FIXED_TODAY,
        )
        self.assertEqual(extracted["first"], "004615")
        self.assertEqual(extracted["near1"], "004614,004616")

        # Short/stripped leading zero value must be rejected (never silently zfilled)
        short_width = row_to_api_payload(lz_row)
        short_width["response"]["result"]["data"]["first"]["number"] = [{"value": "4615"}]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                short_width,
                expected_date=datetime.date(2026, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("invalid_width", {d["code"] for d in ctx.exception.diagnostics})

        # Over-wide value must be rejected (never silently dropped)
        over_wide = row_to_api_payload(lz_row)
        over_wide["response"]["result"]["data"]["first"]["number"] = [{"value": "0046159"}]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                over_wide,
                expected_date=datetime.date(2026, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("invalid_width", {d["code"] for d in ctx.exception.diagnostics})

        # Non-digit conversion error must be rejected (never silently stripped)
        non_digit = row_to_api_payload(lz_row)
        non_digit["response"]["result"]["data"]["last2"]["number"] = [{"value": "0A"}]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                non_digit,
                expected_date=datetime.date(2026, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("conversion_error", {d["code"] for d in ctx.exception.diagnostics})

        # Integer value instead of string must be rejected to protect leading zeros
        int_value = row_to_api_payload(lz_row)
        int_value["response"]["result"]["data"]["first"]["number"] = [{"value": 4615}]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                int_value,
                expected_date=datetime.date(2026, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("conversion_error", {d["code"] for d in ctx.exception.diagnostics})

        # Invalid near1 mismatch must be rejected
        bad_near1 = row_to_api_payload(lz_row)
        bad_near1["response"]["result"]["data"]["near1"]["number"] = [
            {"value": "004614"},
            {"value": "004619"},
        ]
        with self.assertRaises(DataIntegrityError) as ctx:
            query.extract_lottery_data(
                bad_near1,
                expected_date=datetime.date(2026, 8, 16),
                today=FIXED_TODAY,
            )
        self.assertIn("invalid_near1", {d["code"] for d in ctx.exception.diagnostics})

    def test_preserves_multiset_duplicate_winning_number_2019_08_01(self):
        dup_row = self.fixtures["2019-08-01"]
        payload = row_to_api_payload(dup_row)
        extracted = query.extract_lottery_data(
            payload,
            expected_date=datetime.date(2019, 8, 1),
            today=FIXED_TODAY,
        )
        fifth_numbers = extracted["fifth"].split(",")
        self.assertEqual(len(fifth_numbers), 100)
        self.assertEqual(Counter(fifth_numbers)["354809"], 2)

    def test_near1_wraparound_with_leading_zeros(self):
        row_zero = dict(self.fixtures["2026-08-16"])
        row_zero["first"] = "000000"
        row_zero["near1"] = "000001,999999"
        extracted_zero = query.extract_lottery_data(
            row_to_api_payload(row_zero),
            expected_date=datetime.date(2026, 8, 16),
            today=FIXED_TODAY,
        )
        self.assertEqual(extracted_zero["first"], "000000")
        self.assertEqual(extracted_zero["near1"], "000001,999999")

        row_max = dict(self.fixtures["2026-08-16"])
        row_max["first"] = "999999"
        row_max["near1"] = "000000,999998"
        extracted_max = query.extract_lottery_data(
            row_to_api_payload(row_max),
            expected_date=datetime.date(2026, 8, 16),
            today=FIXED_TODAY,
        )
        self.assertEqual(extracted_max["first"], "999999")
        self.assertEqual(extracted_max["near1"], "000000,999998")


class PromotionHashPreservationAndLegacyAnomalyTests(OfflineNetworkGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = load_authoritative_draws(
            [
                "2012-03-01",
                "2015-08-16",
                "2015-09-01",
                "2019-08-01",
                "2026-08-16",
                "2026-12-01",
            ]
        )

    def _seed_valid_outputs(self, tmpdir, rows):
        raw_path = os.path.join(tmpdir, "lottery_results.csv")
        looker_path = os.path.join(tmpdir, "lottery_results_looker_ready.csv")
        query.promote_lottery_outputs(
            rows,
            raw_filename=raw_path,
            looker_filename=looker_path,
            today=FIXED_TODAY,
        )
        return raw_path, looker_path

    def test_rejected_replacement_preserves_existing_valid_row_and_both_output_hashes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            initial_rows = [
                self.fixtures["2015-08-16"],
                self.fixtures["2026-08-16"],
                self.fixtures["2026-12-01"],
            ]
            raw_path, looker_path = self._seed_valid_outputs(tmpdir, initial_rows)
            raw_hash_before = sha256_file(raw_path)
            looker_hash_before = sha256_file(looker_path)

            # Attempt overwrite_existing with a corrupted replacement for 2026-12-01
            bad_replacement = row_to_api_payload(self.fixtures["2026-12-01"])
            bad_replacement["response"]["result"]["data"]["fifth"]["number"] = (
                bad_replacement["response"]["result"]["data"]["fifth"]["number"][:-1]
            )

            # In-memory apply_draw_update must preserve the existing valid row
            all_data = {r["date"]: dict(r) for r in initial_rows}
            with self.assertRaises(DataIntegrityError) as ctx:
                query.apply_draw_update(
                    all_data,
                    datetime.date(2026, 12, 1),
                    bad_replacement,
                    today=FIXED_TODAY,
                )
            self.assertIn("preserved existing row", str(ctx.exception).lower())
            self.assertEqual(all_data["2026-12-01"], self.fixtures["2026-12-01"])

            # End-to-end collect_all_data + promote_lottery_outputs rejects and preserves both hashes
            with mock.patch.object(query, "fetch_lottery_result", return_value=bad_replacement):
                with self.assertRaises(DataIntegrityError):
                    rows = query.collect_all_data(
                        start_date=datetime.date(2026, 12, 1),
                        end_date=datetime.date(2026, 12, 1),
                        overwrite_existing=True,
                        filename=raw_path,
                        today=FIXED_TODAY,
                        sleep_seconds=0,
                    )
                    query.promote_lottery_outputs(
                        rows,
                        raw_filename=raw_path,
                        looker_filename=looker_path,
                        today=FIXED_TODAY,
                    )

            self.assertEqual(sha256_file(raw_path), raw_hash_before)
            self.assertEqual(sha256_file(looker_path), looker_hash_before)

    def test_looker_parity_failure_before_promotion_preserves_both_output_hashes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            initial_rows = [
                self.fixtures["2015-08-16"],
                self.fixtures["2019-08-01"],
            ]
            raw_path, looker_path = self._seed_valid_outputs(tmpdir, initial_rows)
            raw_hash_before = sha256_file(raw_path)
            looker_hash_before = sha256_file(looker_path)

            candidate_rows = initial_rows + [self.fixtures["2026-08-16"]]

            # Inject a broken Looker serializer that drops one duplicate record during staging
            real_serialize = query_locker.serialize_looker_records

            def broken_serialize(records):
                # Drop one of the two '354809' rows from 2019-08-01 fifth prize
                dropped = False
                corrupted = []
                for rec in records:
                    if not dropped and rec == ["2019-08-01", "fifth", "354809"]:
                        dropped = True
                        continue
                    corrupted.append(rec)
                return real_serialize(corrupted)

            with mock.patch.object(query_locker, "serialize_looker_records", side_effect=broken_serialize):
                with self.assertRaises(DataIntegrityError):
                    query.promote_lottery_outputs(
                        candidate_rows,
                        raw_filename=raw_path,
                        looker_filename=looker_path,
                        today=FIXED_TODAY,
                    )

            # BOTH raw and Looker outputs must remain byte-for-byte identical
            self.assertEqual(sha256_file(raw_path), raw_hash_before)
            self.assertEqual(sha256_file(looker_path), looker_hash_before)

            # Verify no stray temp files left behind
            leftover_temps = [name for name in os.listdir(tmpdir) if name.endswith(".tmp")]
            self.assertEqual(leftover_temps, [])

    def test_raw_to_looker_multiset_parity_detects_multiplicity_swap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rows = [self.fixtures["2019-08-01"]]
            raw_path, looker_path = self._seed_valid_outputs(tmpdir, rows)

            # Replace one occurrence of duplicate '354809' with another valid 6-digit number
            # so row count (173) and per-era counts (100 fifth) still look valid, but multiset differs!
            with open(looker_path, "r", encoding="utf-8", newline="") as f:
                looker_rows = list(csv.reader(f))

            header, body = looker_rows[0], looker_rows[1:]
            replaced = False
            for rec in body:
                if not replaced and rec == ["2019-08-01", "fifth", "354809"]:
                    rec[2] = "000001"
                    replaced = True
                    break
            self.assertTrue(replaced)

            corrupted_looker = os.path.join(tmpdir, "corrupted_looker.csv")
            with open(corrupted_looker, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(header)
                writer.writerows(body)

            with self.assertRaises(DataIntegrityError) as ctx:
                validate_raw_looker_parity(raw_path, corrupted_looker, today=FIXED_TODAY)
            codes = {d["code"] for d in ctx.exception.diagnostics}
            self.assertIn("parity_missing_record", codes)
            self.assertIn("parity_extra_record", codes)

    def test_query_locker_rejects_malformed_raw_and_preserves_existing_looker_hash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            valid_rows = [self.fixtures["2026-08-16"]]
            raw_path, looker_path = self._seed_valid_outputs(tmpdir, valid_rows)
            looker_hash_before = sha256_file(looker_path)

            bad_raw_path = os.path.join(tmpdir, "bad_raw.csv")
            bad_row = dict(self.fixtures["2026-08-16"])
            bad_row["first"] = "4615"  # Stripped leading zeros (conversion/width error)
            write_raw_csv(bad_raw_path, [bad_row])

            with self.assertRaises(DataIntegrityError) as ctx:
                query_locker.transform_lottery_data(bad_raw_path, looker_path, today=FIXED_TODAY)
            self.assertIn("invalid_width", {d["code"] for d in ctx.exception.diagnostics})
            self.assertEqual(sha256_file(looker_path), looker_hash_before)

    def test_distinguishes_unchanged_legacy_anomaly_from_new_or_changed_rows(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Build a baseline containing an existing legacy anomaly on 2012-03-01 (99 fifth prizes)
            legacy_row = dict(self.fixtures["2012-03-01"])
            legacy_fifth = legacy_row["fifth"].split(",")
            self.assertEqual(len(legacy_fifth), 100)
            legacy_row["fifth"] = ",".join(legacy_fifth[:-1])  # 99 fifth prizes (legacy anomaly)

            valid_existing = self.fixtures["2026-08-16"]
            baseline_rows = [legacy_row, valid_existing]

            raw_path = os.path.join(tmpdir, "lottery_results.csv")
            looker_path = os.path.join(tmpdir, "lottery_results_looker_ready.csv")
            write_raw_csv(raw_path, baseline_rows)
            # Generate matching baseline Looker CSV using baseline_rows to acknowledge unchanged legacy row
            query_locker.transform_lottery_data(
                raw_path,
                looker_path,
                baseline_rows=baseline_rows,
                today=FIXED_TODAY,
            )

            raw_hash_baseline = sha256_file(raw_path)
            looker_hash_baseline = sha256_file(looker_path)

            # 1) Adding a NEW row with the same 99-fifth anomaly MUST be rejected (both hashes preserved)
            bad_new_row = dict(self.fixtures["2026-12-01"])
            bad_new_row["fifth"] = ",".join(bad_new_row["fifth"].split(",")[:-1])
            with self.assertRaises(DataIntegrityError) as ctx:
                query.promote_lottery_outputs(
                    baseline_rows + [bad_new_row],
                    raw_filename=raw_path,
                    looker_filename=looker_path,
                    today=FIXED_TODAY,
                )
            self.assertTrue(any(d["row_status"] == "new" and d["date"] == "2026-12-01" for d in ctx.exception.diagnostics))
            self.assertEqual(sha256_file(raw_path), raw_hash_baseline)
            self.assertEqual(sha256_file(looker_path), looker_hash_baseline)

            # 2) CHANGING the legacy 2012-03-01 row into another invalid row MUST be rejected (both hashes preserved)
            changed_bad_legacy = dict(legacy_row)
            changed_bad_legacy["fifth"] = ",".join(legacy_fifth[:-2])  # Changed from 99 to 98
            with self.assertRaises(DataIntegrityError) as ctx:
                query.promote_lottery_outputs(
                    [changed_bad_legacy, valid_existing],
                    raw_filename=raw_path,
                    looker_filename=looker_path,
                    today=FIXED_TODAY,
                )
            self.assertTrue(
                any(d["row_status"] == "changed" and d["date"] == "2012-03-01" for d in ctx.exception.diagnostics)
            )
            self.assertEqual(sha256_file(raw_path), raw_hash_baseline)
            self.assertEqual(sha256_file(looker_path), looker_hash_baseline)

            # 3) Adding a VALID new row (2026-12-01) while legacy 2012-03-01 is UNCHANGED MUST SUCCEED
            #    and report the unchanged legacy anomaly clearly in diagnostics
            valid_new_row = self.fixtures["2026-12-01"]
            result = query.promote_lottery_outputs(
                baseline_rows + [valid_new_row],
                raw_filename=raw_path,
                looker_filename=looker_path,
                today=FIXED_TODAY,
            )
            self.assertEqual(result["raw"]["row_count"], 3)
            self.assertEqual(result["raw"]["new_dates"], ["2026-12-01"])
            self.assertEqual(len(result["raw"]["legacy_anomalies"]), 1)
            self.assertEqual(result["raw"]["legacy_anomalies"][0]["date"], "2012-03-01")
            self.assertEqual(result["raw"]["legacy_anomalies"][0]["row_status"], "unchanged_legacy")
            self.assertEqual(result["looker"]["unique_dates"], 3)
            self.assertEqual(result["looker"]["row_count"], 172 + 173 + 173)
            validate_raw_looker_parity(raw_path, looker_path, today=FIXED_TODAY)

            # 4) Repairing the legacy 2012-03-01 row with a VALID complete replacement succeeds & clears legacy anomalies
            repaired_result = query.promote_lottery_outputs(
                [self.fixtures["2012-03-01"], valid_existing, valid_new_row],
                raw_filename=raw_path,
                looker_filename=looker_path,
                today=FIXED_TODAY,
            )
            self.assertEqual(repaired_result["raw"]["legacy_anomalies"], [])
            self.assertEqual(repaired_result["raw"]["changed_dates"], ["2012-03-01"])
            self.assertEqual(repaired_result["looker"]["row_count"], 173 * 3)
            # Standalone strict validation now passes without needing a baseline
            standalone_info = validate_csv_integrity(raw_path, today=FIXED_TODAY)
            self.assertEqual(standalone_info["legacy_anomalies"], [])
            standalone_looker = validate_looker_csv(looker_path, raw_csv_path=raw_path, today=FIXED_TODAY)
            self.assertEqual(standalone_looker["legacy_anomalies"], [])

    def test_unpublished_response_preserves_existing_row_while_wrong_date_empty_rejects(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            initial_rows = [self.fixtures["2026-12-01"]]
            raw_path, looker_path = self._seed_valid_outputs(tmpdir, initial_rows)
            raw_hash_before = sha256_file(raw_path)
            looker_hash_before = sha256_file(looker_path)

            # Clean unpublished response (result=None) preserves existing row without error
            unpublished = {"statusCode": 200, "response": {"status": True, "result": None}}
            with mock.patch.object(query, "fetch_lottery_result", return_value=unpublished):
                rows = query.collect_all_data(
                    start_date=datetime.date(2026, 12, 1),
                    end_date=datetime.date(2026, 12, 1),
                    overwrite_existing=True,
                    filename=raw_path,
                    today=FIXED_TODAY,
                    sleep_seconds=0,
                )
            self.assertEqual(rows, initial_rows)

            # Empty data with mismatched date MUST be rejected and preserve both hashes
            wrong_date_empty = {
                "statusCode": 200,
                "response": {"status": True, "result": {"date": "2026-11-16", "data": {}}},
            }
            with mock.patch.object(query, "fetch_lottery_result", return_value=wrong_date_empty):
                with self.assertRaises(DataIntegrityError) as ctx:
                    query.collect_all_data(
                        start_date=datetime.date(2026, 12, 1),
                        end_date=datetime.date(2026, 12, 1),
                        overwrite_existing=True,
                        filename=raw_path,
                        today=FIXED_TODAY,
                        sleep_seconds=0,
                    )
            self.assertEqual(ctx.exception.diagnostics[0]["code"], "draw_identity_mismatch")
            self.assertEqual(sha256_file(raw_path), raw_hash_before)
            self.assertEqual(sha256_file(looker_path), looker_hash_before)

    def test_save_to_csv_rejects_dropped_existing_date_and_preserves_hash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            initial_rows = [self.fixtures["2026-08-16"], self.fixtures["2026-12-01"]]
            raw_path, _ = self._seed_valid_outputs(tmpdir, initial_rows)
            raw_hash_before = sha256_file(raw_path)

            # Attempting to replace 2026-08-16 with a different date drops an existing draw identity
            swapped_rows = [self.fixtures["2015-09-01"], self.fixtures["2026-12-01"]]
            with self.assertRaises(DataIntegrityError) as ctx:
                query.save_to_csv(swapped_rows, filename=raw_path, today=FIXED_TODAY)
            self.assertIn("missing_existing_date", {d["code"] for d in ctx.exception.diagnostics})
            self.assertEqual(sha256_file(raw_path), raw_hash_before)
            self.assertEqual([f for f in os.listdir(tmpdir) if f.endswith(".tmp")], [])


if __name__ == "__main__":
    unittest.main()
