import csv
import io
import os
from pathlib import Path
import tempfile

from validators import (
    DataIntegrityError,
    FIELD_NAMES,
    LOOKER_FIELD_NAMES,
    PRIZE_ORDER,
    PRIZE_WIDTHS,
    make_diagnostic,
    parse_raw_prize_cell,
    parse_strict_iso_date,
    validate_csv_integrity,
    validate_csv_schema,
    validate_looker_csv,
    validate_prize_number,
)

PRIZE_COLUMNS = list(PRIZE_ORDER)
REQUIRED_COLUMNS = list(FIELD_NAMES)


def sanitize_number(value):
    """Validate and return an ASCII digit string without stripping or mangling characters."""
    if not isinstance(value, str):
        raise DataIntegrityError(
            f"Prize value must be a string, got {type(value).__name__}",
            [make_diagnostic("conversion_error", f"Expected string prize value, got {type(value).__name__}")],
        )
    cleaned = value.strip()
    if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
        raise DataIntegrityError(
            f"Malformed non-digit prize value: '{value}'",
            [make_diagnostic("conversion_error", f"Malformed non-digit prize value: '{value}'")],
        )
    return cleaned


def normalize_prize_value(prize_name, value, *, draw_date=None):
    """Strictly validate a prize number, preserving leading zeros and rejecting width/format errors."""
    return validate_prize_number(prize_name, value, draw_date=draw_date)


def assert_required_columns(header):
    if header is None:
        raise DataIntegrityError(
            "CSV has no header",
            [make_diagnostic("missing_header", "CSV has no header")],
        )
    missing = [col for col in REQUIRED_COLUMNS if col not in header]
    if missing:
        raise DataIntegrityError(
            f"Missing required lottery columns: {', '.join(missing)}",
            [make_diagnostic("missing_category", f"Missing required columns: {', '.join(missing)}")],
        )
    extra = [col for col in header if col not in REQUIRED_COLUMNS]
    if extra:
        raise DataIntegrityError(
            f"Unexpected lottery columns: {', '.join(extra)}",
            [make_diagnostic("unexpected_column", f"Unexpected columns: {', '.join(extra)}")],
        )


def is_iso_date(value):
    try:
        parse_strict_iso_date(value)
        return True
    except DataIntegrityError:
        return False


def append_prize_records(records, row_date, prize, raw_values, *, row_number=None):
    """Strictly parse a raw prize cell and append [date, prize_type, number] tuples."""
    parsed_date = parse_strict_iso_date(row_date, context=f"row {row_number or '?'} date")
    iso_date = parsed_date.isoformat()
    numbers = parse_raw_prize_cell(
        prize,
        raw_values,
        draw_date=iso_date,
        row_number=row_number,
    )
    for number in numbers:
        records.append([iso_date, prize, number])


def serialize_looker_records(records):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(LOOKER_FIELD_NAMES)
    writer.writerows(records)
    return output.getvalue()


def build_looker_records(input_filename, *, baseline_rows=None, today=None):
    """Validate raw CSV and build deterministic sorted Looker records preserving multiplicity."""
    validate_csv_schema(input_filename)
    raw_info = validate_csv_integrity(
        input_filename,
        baseline_rows=baseline_rows,
        today=today,
    )

    records = []
    with open(input_filename, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert_required_columns(reader.fieldnames)

        for row_number, row in enumerate(reader, start=2):
            for prize in PRIZE_COLUMNS:
                append_prize_records(
                    records,
                    row.get("date", ""),
                    prize,
                    row.get(prize, ""),
                    row_number=row_number,
                )

    if not records:
        raise DataIntegrityError(
            "No lottery records were produced for Looker transform.",
            [make_diagnostic("empty_dataset", "Looker transform produced zero records")],
        )

    records.sort()
    return records, raw_info


def transform_lottery_data(input_filename, output_filename, *, baseline_rows=None, today=None):
    """Transform raw lottery CSV to Looker CSV with strict validation and atomic promotion.

    Validates raw input, staged Looker output, and raw-to-Looker multiset parity before
    replacing output_filename. On any error, output_filename is left completely untouched.
    """
    records, raw_info = build_looker_records(
        input_filename,
        baseline_rows=baseline_rows,
        today=today,
    )
    serialized = serialize_looker_records(records)
    serialized_bytes = serialized.encode("utf-8")

    output_path = Path(output_filename)
    output_dir = output_path.parent if str(output_path.parent) else Path(".")
    output_dir.mkdir(parents=True, exist_ok=True)

    temp_filename = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=str(output_dir),
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_filename = temp_file.name
            temp_file.write(serialized)

        looker_info = validate_looker_csv(
            temp_filename,
            today=today,
            raw_csv_path=input_filename,
            baseline_raw_rows=baseline_rows,
        )

        if output_path.exists() and output_path.read_bytes() == serialized_bytes:
            os.remove(temp_filename)
            temp_filename = None
        else:
            os.replace(temp_filename, output_filename)
            temp_filename = None

        return {
            "record_count": len(records),
            "raw_info": raw_info,
            "looker_info": looker_info,
        }
    except Exception:
        if temp_filename and os.path.exists(temp_filename):
            os.remove(temp_filename)
        raise


if __name__ == "__main__":
    transform_lottery_data("lottery_results.csv", "lottery_results_looker_ready.csv")
    print("✅ Looker-ready dataset saved as 'lottery_results_looker_ready.csv'")
