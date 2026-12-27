"""
Tests for data validators module.

Validates:
- CSV schema validation
- Strict data integrity and per-era completeness checks
- Looker CSV format and raw-to-Looker multiset parity
"""

import csv
import datetime
import os
import tempfile
import unittest

from validators import (
    DataIntegrityError,
    FIELD_NAMES,
    PRIZE_ORDER,
    REQUIRED_COLUMNS,
    validate_csv_integrity,
    validate_csv_schema,
    validate_looker_csv,
    validate_raw_looker_parity,
)


def make_valid_draw_row(date_str="2024-01-01", *, pre_2015=False, first="004615"):
    first_num = int(first)
    near1 = sorted([
        f"{(first_num - 1) % 1_000_000:06d}",
        f"{(first_num + 1) % 1_000_000:06d}",
    ])
    row = {
        "date": date_str,
        "first": first,
        "second": ",".join(f"{i:06d}" for i in range(1, 6)),
        "third": ",".join(f"{100 + i:06d}" for i in range(10)),
        "fourth": ",".join(f"{1000 + i:06d}" for i in range(50)),
        "fifth": ",".join(f"{2000 + i:06d}" for i in range(100)),
        "last2": "05",
        "last3f": "" if pre_2015 else "007,234",
        "last3b": "012,123,456,789" if pre_2015 else "012,789",
        "near1": ",".join(near1),
    }
    return row


def write_raw_csv(path, rows, fieldnames=None):
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames or FIELD_NAMES)
        writer.writeheader()
        writer.writerows(rows)


def write_looker_csv_from_rows(path, rows):
    records = []
    for row in rows:
        for prize in PRIZE_ORDER:
            cell = (row.get(prize) or "").strip()
            if not cell:
                continue
            for num in cell.split(","):
                records.append([row["date"], prize, num.strip()])
    records.sort()
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "prize_type", "number"])
        writer.writerows(records)


class ValidateCsvSchemaTests(unittest.TestCase):
    """Test CSV schema validation."""

    def test_valid_schema_with_all_columns(self):
        """Should pass when all required columns present."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "valid.csv")
            write_raw_csv(path, [make_valid_draw_row("2024-01-01")])
            self.assertTrue(validate_csv_schema(path))

    def test_missing_required_column_fails(self):
        """Should fail when required column missing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "missing.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "first", "second"])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_schema(path)
            self.assertIn("missing required columns", str(ctx.exception).lower())

    def test_unexpected_extra_column_fails(self):
        """Should fail when unexpected extra column is present."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "extra.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(FIELD_NAMES + ["unexpected"])

            with self.assertRaises(DataIntegrityError) as ctx:
                validate_csv_schema(path)
            self.assertIn("unexpected columns", str(ctx.exception).lower())

    def test_file_not_found_fails(self):
        """Should fail if file doesn't exist."""
        with self.assertRaises(FileNotFoundError):
            validate_csv_schema("/nonexistent/path/file.csv")

    def test_empty_file_fails(self):
        """Should fail if file has no header."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "empty.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("")

            with self.assertRaises(ValueError):
                validate_csv_schema(path)


class ValidateCsvIntegrityTests(unittest.TestCase):
    """Test CSV data integrity validation."""

    def test_valid_data_passes(self):
        """Valid complete draw data with leading zeros should pass integrity check."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "valid.csv")
            write_raw_csv(path, [make_valid_draw_row("2024-01-01", first="004615")])

            info = validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertEqual(info["row_count"], 1)
            self.assertEqual(info["date_range"], (datetime.date(2024, 1, 1), datetime.date(2024, 1, 1)))
            self.assertEqual(info["legacy_anomalies"], [])

    def test_incomplete_draw_fails(self):
        """Partial draw missing required prize counts should fail validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "partial.csv")
            write_raw_csv(
                path,
                [
                    {
                        "date": "2024-01-01",
                        "first": "123456",
                        "second": "789012",
                        "third": "",
                        "fourth": "",
                        "fifth": "",
                        "last2": "34",
                        "last3f": "567",
                        "last3b": "012",
                        "near1": "123455,123457",
                    }
                ],
            )
            with self.assertRaises(DataIntegrityError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertIn("count mismatch", str(ctx.exception).lower())

    def test_duplicate_dates_fail(self):
        """Duplicate dates should fail validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "dup.csv")
            row = make_valid_draw_row("2024-01-01")
            write_raw_csv(path, [row, dict(row)])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertIn("duplicate", str(ctx.exception).lower())

    def test_missing_date_fails(self):
        """Row without date should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "missing_date.csv")
            row = make_valid_draw_row("")
            write_raw_csv(path, [row])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertIn("missing date", str(ctx.exception).lower())

    def test_invalid_date_format_fails(self):
        """Invalid date format should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "bad_date.csv")
            row = make_valid_draw_row("01-01-2024")
            write_raw_csv(path, [row])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertIn("invalid date format", str(ctx.exception).lower())

    def test_future_date_fails(self):
        """Future dates should fail validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "future.csv")
            future_date = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
            write_raw_csv(path, [make_valid_draw_row(future_date)])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path)
            self.assertIn("future", str(ctx.exception).lower())

    def test_no_data_rows_fails(self):
        """Empty CSV should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "no_rows.csv")
            write_raw_csv(path, [])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path)
            self.assertIn("no data rows", str(ctx.exception).lower())

    def test_row_count_decrease_fails(self):
        """Row count should not decrease."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "decreased.csv")
            write_raw_csv(path, [make_valid_draw_row("2024-01-01")])

            with self.assertRaises(ValueError) as ctx:
                validate_csv_integrity(path, previous_row_count=10, today=datetime.date(2026, 12, 27))
            self.assertIn("row count decreased", str(ctx.exception).lower())

    def test_wrong_width_and_non_digits_fail(self):
        """Stripped leading zero (wrong width) and non-digits should fail with diagnostics."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "bad_width.csv")
            row = make_valid_draw_row("2024-01-01")
            row["first"] = "4615"  # Missing leading zeros
            row["last2"] = "5A"  # Non-digit conversion error
            write_raw_csv(path, [row])

            with self.assertRaises(DataIntegrityError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            codes = {d["code"] for d in ctx.exception.diagnostics}
            self.assertIn("invalid_width", codes)
            self.assertIn("conversion_error", codes)

    def test_unsorted_dates_fail(self):
        """Out-of-order dates should fail validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "unsorted.csv")
            write_raw_csv(
                path,
                [
                    make_valid_draw_row("2024-01-16"),
                    make_valid_draw_row("2024-01-01"),
                ],
            )
            with self.assertRaises(DataIntegrityError) as ctx:
                validate_csv_integrity(path, today=datetime.date(2026, 12, 27))
            self.assertIn("chronological order", str(ctx.exception).lower())


class ValidateLookerCsvTests(unittest.TestCase):
    """Test Looker CSV format and parity validation."""

    def test_valid_looker_csv_passes(self):
        """Valid complete Looker CSV should pass and match raw multiset parity."""
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_path = os.path.join(tmpdir, "raw.csv")
            looker_path = os.path.join(tmpdir, "looker.csv")
            rows = [make_valid_draw_row("2024-01-01", first="004615")]
            write_raw_csv(raw_path, rows)
            write_looker_csv_from_rows(looker_path, rows)

            info = validate_looker_csv(
                looker_path,
                raw_csv_path=raw_path,
                today=datetime.date(2026, 12, 27),
            )
            self.assertEqual(info["row_count"], 173)
            self.assertEqual(info["unique_dates"], 1)
            parity = validate_raw_looker_parity(raw_path, looker_path, today=datetime.date(2026, 12, 27))
            self.assertEqual(parity["raw_record_count"], 173)
            self.assertEqual(parity["looker_record_count"], 173)

    def test_wrong_schema_fails(self):
        """Wrong column names should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "wrong_schema.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "prize", "value"])
                writer.writerow(["2024-01-01", "first", "123456"])

            with self.assertRaises(ValueError) as ctx:
                validate_looker_csv(path)
            self.assertIn("wrong schema", str(ctx.exception).lower())

    def test_no_data_rows_fails(self):
        """Looker CSV with no data should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "empty.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "prize_type", "number"])

            with self.assertRaises(ValueError) as ctx:
                validate_looker_csv(path)
            self.assertIn("no data rows", str(ctx.exception).lower())

    def test_missing_date_fails(self):
        """Row without date should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "missing_date.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "prize_type", "number"])
                writer.writerow(["", "first", "123456"])

            with self.assertRaises(ValueError) as ctx:
                validate_looker_csv(path)
            self.assertIn("missing date", str(ctx.exception).lower())

    def test_unknown_category_in_looker_fails(self):
        """Unknown prize_type category should fail validation."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "bad_cat.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["date", "prize_type", "number"])
                writer.writerow(["2024-01-01", "sixth", "123456"])

            with self.assertRaises(DataIntegrityError) as ctx:
                validate_looker_csv(path, today=datetime.date(2026, 12, 27))
            self.assertIn("unknown prize_type", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
