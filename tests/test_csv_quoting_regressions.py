"""Offline regressions: malformed CSV quoting must be rejected, never repaired (issue #19)."""

import csv
import datetime
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import query
import query_locker
import validators
from tests.test_integrity_regressions import OfflineNetworkGuardMixin, sha256_file, write_raw_csv
from tests.test_validators import make_valid_draw_row
from validators import DataIntegrityError

TODAY = datetime.date(2026, 12, 27)

# Each of these cells reads as 06, or swallows the rest of the file, in Python's default CSV mode.
SILENTLY_REPAIRED = {
    "digit after closing quote": '"0"6',
    "empty quotes before digits": '""06',
    "space after closing quote": '"06" ',
    "quote never closed": '"06',
}
# These were already rejected as non-digits and must stay rejected.
LITERAL_QUOTES = {
    "quote inside unquoted cell": '0"6',
    "escaped quote inside quoted cell": '"0""6"',
    "space before opening quote": ' "06"',
}


class MalformedQuotingTests(OfflineNetworkGuardMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.raw, self.looker = str(self.dir / "raw.csv"), str(self.dir / "looker.csv")
        self.rows = [make_valid_draw_row("2026-11-16"), make_valid_draw_row("2026-12-01")]
        for row in self.rows:
            row["last2"] = "06"
        write_raw_csv(self.raw, self.rows)
        query_locker.transform_lottery_data(self.raw, self.looker, today=TODAY)

    def _corrupt(self, path, old, new):
        """Replace the last occurrence, so an unclosed quote runs to the end of the file."""
        text = Path(path).read_bytes().decode("utf-8")
        head, found, tail = text.rpartition(old)
        self.assertTrue(found)
        Path(path).write_bytes((head + new + tail).encode("utf-8"))

    def test_every_raw_reader_rejects_malformed_cells(self):
        readers = {
            "validate_csv_integrity": lambda: validators.validate_csv_integrity(self.raw, today=TODAY),
            "build_raw_multiset": lambda: validators.build_raw_multiset(self.raw),
            "parity": lambda: validators.validate_raw_looker_parity(self.raw, self.looker, today=TODAY),
            "build_looker_records": lambda: query_locker.build_looker_records(self.raw, today=TODAY),
        }
        good = Path(self.raw).read_bytes()
        for name, cell in {**SILENTLY_REPAIRED, **LITERAL_QUOTES}.items():
            Path(self.raw).write_bytes(good)
            self._corrupt(self.raw, ",06,", f",{cell},")
            for reader_name, read in readers.items():
                with self.subTest(cell=name, reader=reader_name), self.assertRaises(DataIntegrityError) as ctx:
                    read()
                if name in SILENTLY_REPAIRED:
                    self.assertEqual(ctx.exception.diagnostics[0]["code"], "malformed_csv")

    def test_malformed_header_date_and_last_cell_are_rejected(self):
        good = Path(self.raw).read_bytes()
        cases = {
            "header": ("date,first", '"da"te,first'),
            "date": ("2026-12-01", '"2026-12"-01'),
            "unclosed last cell": ('"004614,004616"\r\n', '"004614,004616'),
        }
        for name, (old, new) in cases.items():
            with self.subTest(name):
                Path(self.raw).write_bytes(good)
                self._corrupt(self.raw, old, new)
                with self.assertRaises(DataIntegrityError):
                    validators.validate_csv_integrity(self.raw, today=TODAY)

    def test_looker_reader_rejects_malformed_cells(self):
        good = Path(self.looker).read_bytes()
        for name, cell in {**SILENTLY_REPAIRED, **LITERAL_QUOTES}.items():
            with self.subTest(name):
                Path(self.looker).write_bytes(good)
                self._corrupt(self.looker, "last2,06", f"last2,{cell}")
                with self.assertRaises(DataIntegrityError):
                    validators.validate_looker_csv(self.looker, today=TODAY)

    def test_malformed_raw_never_replaces_good_looker_data(self):
        before = sha256_file(self.looker)
        for name, cell in SILENTLY_REPAIRED.items():
            with self.subTest(name):
                self.rows[-1]["last2"] = "99"  # Differs from the good Looker file.
                write_raw_csv(self.raw, self.rows)
                self._corrupt(self.raw, ",99,", f",{cell},")
                with self.assertRaises(DataIntegrityError):
                    query_locker.transform_lottery_data(self.raw, self.looker, today=TODAY)
                self.assertEqual(sha256_file(self.looker), before)
                self.assertEqual(sorted(os.listdir(self.dir)), ["looker.csv", "raw.csv"])

    def test_sync_stops_on_malformed_local_file_without_rewriting_it(self):
        self._corrupt(self.raw, ",06,", ',"0"6,')
        before = sha256_file(self.raw), sha256_file(self.looker)
        with self.assertRaises(DataIntegrityError):
            query.collect_all_data(filename=self.raw, today=datetime.date(2026, 12, 2), sleep_seconds=0)
        with self.assertRaises(DataIntegrityError):
            query.promote_lottery_outputs(self.rows, self.raw, self.looker, today=TODAY)
        self.assertEqual((sha256_file(self.raw), sha256_file(self.looker)), before)

    def test_cli_reports_malformed_file_as_a_validation_failure(self):
        self._corrupt(self.raw, ",06,", ',"0"6,')
        result = subprocess.run(
            [sys.executable, validators.__file__, self.raw],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Malformed CSV near line 3", result.stdout.decode("utf-8"))

    def test_valid_quoting_styles_are_equivalent(self):
        expected = validators.build_raw_multiset(self.raw)
        for quoting in (csv.QUOTE_MINIMAL, csv.QUOTE_ALL):
            for newline in ("\n", "\r\n"):
                with self.subTest(quoting=quoting, newline=newline):
                    with open(self.raw, "w", encoding="utf-8", newline="") as f:
                        writer = csv.DictWriter(
                            f, validators.FIELD_NAMES, quoting=quoting, lineterminator=newline
                        )
                        writer.writeheader()
                        writer.writerows(self.rows)
                    validators.validate_csv_integrity(self.raw, today=TODAY)
                    self.assertEqual(validators.build_raw_multiset(self.raw), expected)
                    self.assertEqual(query.read_local_lottery_data(self.raw), self.rows)


if __name__ == "__main__":
    unittest.main()
