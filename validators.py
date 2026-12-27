from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
import datetime
from pathlib import Path
import re


FIELD_NAMES = [
    "date",
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "last2",
    "last3f",
    "last3b",
    "near1",
]
PRIZE_ORDER = (
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "last2",
    "last3f",
    "last3b",
    "near1",
)
REQUIRED_COLUMNS = set(FIELD_NAMES)
PRIZE_COLUMNS = set(PRIZE_ORDER)
LOOKER_FIELD_NAMES = ["date", "prize_type", "number"]

LOTTERY_START_DATE = datetime.date(2010, 3, 1)
# Official GLO reform date verified against committed lottery_results.csv:
# draws before 2015-09-01 have last3f=0 and last3b=4; draws from 2015-09-01 onward
# have last3f=2 and last3b=2 (matching Lottery_price_structure.csv).
POST_2015_ERA_START = datetime.date(2015, 9, 1)

PRIZE_WIDTHS = {
    "first": 6,
    "second": 6,
    "third": 6,
    "fourth": 6,
    "fifth": 6,
    "last2": 2,
    "last3f": 3,
    "last3b": 3,
    "near1": 6,
}

PRE_2015_PRIZE_COUNTS = {
    "first": 1,
    "second": 5,
    "third": 10,
    "fourth": 50,
    "fifth": 100,
    "last2": 1,
    "last3f": 0,
    "last3b": 4,
    "near1": 2,
}

POST_2015_PRIZE_COUNTS = {
    "first": 1,
    "second": 5,
    "third": 10,
    "fourth": 50,
    "fifth": 100,
    "last2": 1,
    "last3f": 2,
    "last3b": 2,
    "near1": 2,
}

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DataIntegrityError(ValueError):
    """Raised when lottery data fails integrity, schema, conversion, or parity validation."""

    def __init__(self, message, diagnostics=None):
        self.diagnostics = list(diagnostics or [])
        if self.diagnostics:
            detail_lines = [f"  - {format_diagnostic(d)}" for d in self.diagnostics[:20]]
            if len(self.diagnostics) > 20:
                detail_lines.append(f"  - ... and {len(self.diagnostics) - 20} more diagnostic(s)")
            full_message = f"{message}\n" + "\n".join(detail_lines)
        else:
            full_message = message
        super().__init__(full_message)


def make_diagnostic(code, message, *, date=None, category=None, row_number=None, row_status=None):
    return {
        "code": code,
        "date": date,
        "category": category,
        "row_number": row_number,
        "row_status": row_status,
        "message": message,
    }


def format_diagnostic(diag):
    parts = [f"[{diag['code']}]"]
    if diag.get("row_status"):
        parts.append(f"({diag['row_status']})")
    if diag.get("row_number") is not None:
        parts.append(f"row={diag['row_number']}")
    if diag.get("date"):
        parts.append(f"date={diag['date']}")
    if diag.get("category"):
        parts.append(f"category={diag['category']}")
    parts.append(diag["message"])
    return " ".join(parts)


def parse_strict_iso_date(value, *, context="date"):
    """Parse a strict YYYY-MM-DD date string without silently accepting non-ISO formats."""
    if not isinstance(value, str):
        raise DataIntegrityError(
            f"Invalid {context} value: expected ISO string YYYY-MM-DD, got {type(value).__name__}",
            [make_diagnostic("invalid_date", f"Expected string for {context}, got {type(value).__name__}")],
        )

    cleaned = value.strip()
    if not cleaned:
        raise DataIntegrityError(
            f"Missing {context}",
            [make_diagnostic("missing_date", f"Missing {context}")],
        )

    if not ISO_DATE_RE.match(cleaned):
        raise DataIntegrityError(
            f"Invalid date format for {context}: '{cleaned}' (expected YYYY-MM-DD)",
            [make_diagnostic("invalid_date", f"Invalid date format: '{cleaned}' (expected YYYY-MM-DD)")],
        )

    try:
        return datetime.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise DataIntegrityError(
            f"Invalid date format for {context}: '{cleaned}' ({exc})",
            [make_diagnostic("invalid_date", f"Invalid calendar date: '{cleaned}' ({exc})")],
        )


def _coerce_date_obj(draw_date):
    if isinstance(draw_date, datetime.datetime):
        return draw_date.date()
    if isinstance(draw_date, datetime.date):
        return draw_date
    return parse_strict_iso_date(draw_date)


def get_era_name(draw_date):
    date_obj = _coerce_date_obj(draw_date)
    if date_obj < POST_2015_ERA_START:
        return "pre-2015-09-01"
    return "post-2015-09-01"


def get_expected_prize_counts(draw_date):
    date_obj = _coerce_date_obj(draw_date)
    if date_obj < POST_2015_ERA_START:
        return dict(PRE_2015_PRIZE_COUNTS)
    return dict(POST_2015_PRIZE_COUNTS)


def compute_expected_near1(first_prize):
    """Return the two valid 6-digit near-first numbers, preserving leading zeros."""
    first_num = int(first_prize)
    return {
        f"{(first_num - 1) % 1_000_000:06d}",
        f"{(first_num + 1) % 1_000_000:06d}",
    }


def validate_prize_number(prize_name, value, *, draw_date=None, row_number=None, row_status=None):
    """Strictly validate a single prize number string, preserving leading zeros."""
    if prize_name not in PRIZE_WIDTHS:
        diag = make_diagnostic(
            "unknown_category",
            f"Unknown prize category: '{prize_name}'",
            date=draw_date,
            category=str(prize_name),
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(f"Unknown prize category: '{prize_name}'", [diag])

    if not isinstance(value, str):
        diag = make_diagnostic(
            "conversion_error",
            f"Prize value must be a string to preserve leading zeros; got {type(value).__name__} ({value!r})",
            date=draw_date,
            category=prize_name,
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    cleaned = value.strip()
    if not cleaned:
        diag = make_diagnostic(
            "conversion_error",
            f"Empty prize value in category '{prize_name}'",
            date=draw_date,
            category=prize_name,
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    if not (cleaned.isascii() and cleaned.isdigit()):
        diag = make_diagnostic(
            "conversion_error",
            f"Non-digit prize value '{value}' in category '{prize_name}'",
            date=draw_date,
            category=prize_name,
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    expected_width = PRIZE_WIDTHS[prize_name]
    if len(cleaned) != expected_width:
        diag = make_diagnostic(
            "invalid_width",
            f"Invalid width for '{prize_name}': '{cleaned}' has length {len(cleaned)}, expected {expected_width}",
            date=draw_date,
            category=prize_name,
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    return cleaned


def parse_raw_prize_cell(prize_name, cell_value, *, draw_date=None, row_number=None, row_status=None):
    """Parse and validate a comma-separated prize cell, preserving multiplicity and leading zeros."""
    if prize_name not in PRIZE_WIDTHS:
        diag = make_diagnostic(
            "unknown_category",
            f"Unknown prize category: '{prize_name}'",
            date=draw_date,
            category=str(prize_name),
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    if cell_value is None:
        return []

    if not isinstance(cell_value, str):
        diag = make_diagnostic(
            "conversion_error",
            f"Prize cell for '{prize_name}' must be a string, got {type(cell_value).__name__}",
            date=draw_date,
            category=prize_name,
            row_number=row_number,
            row_status=row_status,
        )
        raise DataIntegrityError(diag["message"], [diag])

    raw = cell_value.strip()
    if raw == "":
        return []

    numbers = []
    diagnostics = []
    for idx, token in enumerate(raw.split(","), start=1):
        if token.strip() == "":
            diagnostics.append(
                make_diagnostic(
                    "conversion_error",
                    f"Empty token at position {idx} in '{prize_name}' cell '{cell_value}'",
                    date=draw_date,
                    category=prize_name,
                    row_number=row_number,
                    row_status=row_status,
                )
            )
            continue
        try:
            numbers.append(
                validate_prize_number(
                    prize_name,
                    token,
                    draw_date=draw_date,
                    row_number=row_number,
                    row_status=row_status,
                )
            )
        except DataIntegrityError as exc:
            diagnostics.extend(exc.diagnostics)

    if diagnostics:
        raise DataIntegrityError(
            f"Invalid prize cell in '{prize_name}' for date {draw_date or 'unknown'}",
            diagnostics,
        )

    return numbers


def canonicalize_row(row):
    """Produce a canonical string-only dict for exact unchanged-vs-changed row comparison."""
    return {
        field: "" if row.get(field) is None else str(row.get(field)).strip()
        for field in FIELD_NAMES
    }


def inspect_draw_row(row, *, today=None, row_number=None, row_status="new"):
    """Inspect a single raw draw row and separate fatal errors from completeness anomalies.

    Returns:
        tuple: (parsed_date_or_None, parsed_prizes_dict, fatal_diagnostics, anomaly_diagnostics)
    """
    reference_today = today or datetime.date.today()
    fatal = []
    anomalies = []
    parsed_prizes = {}

    if not isinstance(row, dict):
        fatal.append(
            make_diagnostic(
                "conversion_error",
                f"Draw row must be a dict, got {type(row).__name__}",
                row_number=row_number,
                row_status=row_status,
            )
        )
        return None, parsed_prizes, fatal, anomalies

    if None in row and row[None]:
        fatal.append(
            make_diagnostic(
                "unexpected_column",
                f"Row has unexpected extra column values: {row[None]!r}",
                date=(row.get("date") or "").strip() or None,
                row_number=row_number,
                row_status=row_status,
            )
        )

    extra_keys = sorted(k for k in row.keys() if k is not None and k not in REQUIRED_COLUMNS)
    if extra_keys:
        fatal.append(
            make_diagnostic(
                "unexpected_column",
                f"Row has unexpected columns: {', '.join(extra_keys)}",
                date=(row.get("date") or "").strip() or None,
                row_number=row_number,
                row_status=row_status,
            )
        )

    missing_keys = [field for field in FIELD_NAMES if field not in row or row.get(field) is None]
    if missing_keys:
        fatal.append(
            make_diagnostic(
                "missing_category",
                f"Row missing required columns: {', '.join(missing_keys)}",
                date=(row.get("date") or "").strip() or None,
                row_number=row_number,
                row_status=row_status,
            )
        )

    raw_date = row.get("date")
    date_label = raw_date.strip() if isinstance(raw_date, str) else None
    parsed_date = None

    if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
        fatal.append(
            make_diagnostic(
                "missing_date",
                f"Row {row_number or '?'} missing date",
                row_number=row_number,
                row_status=row_status,
            )
        )
    else:
        try:
            parsed_date = parse_strict_iso_date(raw_date, context="draw date")
            date_label = parsed_date.isoformat()
            if parsed_date > reference_today:
                fatal.append(
                    make_diagnostic(
                        "future_date",
                        f"Row {row_number or '?'} has future date: {date_label} (today={reference_today.isoformat()})",
                        date=date_label,
                        row_number=row_number,
                        row_status=row_status,
                    )
                )
        except DataIntegrityError as exc:
            for diag in exc.diagnostics:
                diag["row_number"] = row_number
                diag["row_status"] = row_status
                diag["date"] = date_label
            fatal.extend(exc.diagnostics)

    for prize in PRIZE_ORDER:
        if prize not in row or row.get(prize) is None:
            parsed_prizes[prize] = []
            continue
        try:
            parsed_prizes[prize] = parse_raw_prize_cell(
                prize,
                row[prize],
                draw_date=date_label,
                row_number=row_number,
                row_status=row_status,
            )
        except DataIntegrityError as exc:
            fatal.extend(exc.diagnostics)
            parsed_prizes[prize] = []

    if parsed_date is not None and not fatal:
        era = get_era_name(parsed_date)
        expected_counts = get_expected_prize_counts(parsed_date)

        for prize in PRIZE_ORDER:
            actual_count = len(parsed_prizes[prize])
            expected_count = expected_counts[prize]
            if actual_count != expected_count:
                if expected_count == 0 and actual_count > 0:
                    code = "unexpected_category_for_era"
                    msg = (
                        f"Category '{prize}' must be empty for {era} era, "
                        f"but found {actual_count} value(s)"
                    )
                else:
                    code = "invalid_count"
                    msg = (
                        f"Category '{prize}' count mismatch for {era} era: "
                        f"expected {expected_count}, got {actual_count}"
                    )
                anomalies.append(
                    make_diagnostic(
                        code,
                        msg,
                        date=date_label,
                        category=prize,
                        row_number=row_number,
                        row_status=row_status,
                    )
                )

        first_list = parsed_prizes.get("first", [])
        near1_list = parsed_prizes.get("near1", [])
        if len(first_list) == 1 and len(near1_list) == 2:
            expected_near1 = compute_expected_near1(first_list[0])
            if len(set(near1_list)) != 2 or set(near1_list) != expected_near1:
                anomalies.append(
                    make_diagnostic(
                        "invalid_near1",
                        f"near1 values {near1_list} do not match expected adjacent prizes "
                        f"{sorted(expected_near1)} for first prize '{first_list[0]}'",
                        date=date_label,
                        category="near1",
                        row_number=row_number,
                        row_status=row_status,
                    )
                )

    return parsed_date, parsed_prizes, fatal, anomalies


def validate_draw_row(row, *, today=None, row_number=None, row_status="new"):
    """Strictly validate a single raw draw row; raises DataIntegrityError on any issue."""
    parsed_date, parsed_prizes, fatal, anomalies = inspect_draw_row(
        row,
        today=today,
        row_number=row_number,
        row_status=row_status,
    )
    all_issues = fatal + anomalies
    if all_issues:
        date_text = parsed_date.isoformat() if parsed_date else (row.get("date") if isinstance(row, dict) else "unknown")
        raise DataIntegrityError(
            f"Draw row validation failed for date '{date_text}' ({len(all_issues)} issue(s))",
            all_issues,
        )
    return parsed_date, parsed_prizes


@contextmanager
def open_strict_csv(csv_path):
    """Open a CSV as a DictReader that rejects malformed quoting instead of repairing it.

    By default Python reads the cell "0"6 as 06 and lets an unclosed quote swallow later rows.
    """
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, strict=True)
        try:
            yield reader
        except csv.Error as err:
            # DictReader.line_num is not updated for a row that fails, so ask the reader it wraps.
            message = f"Malformed CSV near line {reader.reader.line_num} of {csv_path}: {err}"
            raise DataIntegrityError(message, [make_diagnostic("malformed_csv", message)]) from err


def validate_csv_schema(csv_path):
    """Validate raw lottery CSV has exact required columns with no duplicates or extra columns."""
    if not Path(csv_path).exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    with open_strict_csv(csv_path) as reader:
        if reader.fieldnames is None:
            raise DataIntegrityError(
                f"CSV has no header: {csv_path}",
                [make_diagnostic("missing_header", f"CSV has no header: {csv_path}")],
            )

        fieldnames = [name.strip() if isinstance(name, str) else name for name in reader.fieldnames]
        if len(fieldnames) != len(set(fieldnames)):
            duplicates = sorted(name for name, cnt in Counter(fieldnames).items() if cnt > 1)
            raise DataIntegrityError(
                f"CSV has duplicate columns: {', '.join(duplicates)}",
                [make_diagnostic("duplicate_column", f"Duplicate columns: {', '.join(duplicates)}")],
            )

        missing = REQUIRED_COLUMNS - set(fieldnames)
        if missing:
            raise DataIntegrityError(
                f"CSV missing required columns: {', '.join(sorted(missing))}",
                [make_diagnostic("missing_category", f"Missing required columns: {', '.join(sorted(missing))}")],
            )

        extra = set(fieldnames) - REQUIRED_COLUMNS
        if extra:
            raise DataIntegrityError(
                f"CSV has unexpected columns: {', '.join(sorted(extra))}",
                [make_diagnostic("unexpected_column", f"Unexpected columns: {', '.join(sorted(extra))}")],
            )

        return True


def _load_raw_csv_rows(csv_path):
    validate_csv_schema(csv_path)
    with open_strict_csv(csv_path) as reader:
        return list(reader)


def validate_rows_integrity(
    rows,
    *,
    baseline_rows=None,
    previous_row_count=None,
    today=None,
    enforce_sorted=True,
):
    """Validate raw draw rows with per-era completeness and unchanged legacy anomaly tracking."""
    if not rows:
        raise DataIntegrityError(
            "CSV has no data rows",
            [make_diagnostic("empty_dataset", "CSV has no data rows")],
        )

    reference_today = today or datetime.date.today()

    baseline_by_date = None
    if baseline_rows is not None:
        baseline_by_date = {}
        for base_row in baseline_rows:
            base_date = (base_row.get("date") or "").strip()
            if base_date:
                baseline_by_date[base_date] = canonicalize_row(base_row)

    seen_dates = {}
    min_date = None
    max_date = None
    prev_parsed_date = None
    rows_with_data = 0
    fatal_diagnostics = []
    legacy_anomalies = []
    new_dates = []
    changed_dates = []

    for row_number, row in enumerate(rows, start=2):
        raw_date = (row.get("date") or "").strip() if isinstance(row, dict) and isinstance(row.get("date"), str) else ""

        if baseline_by_date is None:
            row_status = "standalone"
        elif raw_date not in baseline_by_date:
            row_status = "new"
        elif canonicalize_row(row) == baseline_by_date[raw_date]:
            row_status = "unchanged"
        else:
            row_status = "changed"

        parsed_date, parsed_prizes, fatal, anomalies = inspect_draw_row(
            row,
            today=reference_today,
            row_number=row_number,
            row_status=row_status,
        )

        fatal_diagnostics.extend(fatal)

        if parsed_date is not None:
            iso_date = parsed_date.isoformat()
            if iso_date in seen_dates:
                fatal_diagnostics.append(
                    make_diagnostic(
                        "duplicate_date",
                        f"Duplicate date: {iso_date} (rows {seen_dates[iso_date]} and {row_number})",
                        date=iso_date,
                        row_number=row_number,
                        row_status=row_status,
                    )
                )
            else:
                seen_dates[iso_date] = row_number

            if enforce_sorted and prev_parsed_date is not None and parsed_date < prev_parsed_date:
                fatal_diagnostics.append(
                    make_diagnostic(
                        "unsorted_dates",
                        f"Dates out of chronological order: {iso_date} appears after {prev_parsed_date.isoformat()}",
                        date=iso_date,
                        row_number=row_number,
                        row_status=row_status,
                    )
                )
            prev_parsed_date = parsed_date

            if min_date is None or parsed_date < min_date:
                min_date = parsed_date
            if max_date is None or parsed_date > max_date:
                max_date = parsed_date

            if row_status == "new":
                new_dates.append(iso_date)
            elif row_status == "changed":
                changed_dates.append(iso_date)

        if any(parsed_prizes.get(col) for col in PRIZE_ORDER):
            rows_with_data += 1

        if anomalies:
            if row_status == "unchanged":
                for diag in anomalies:
                    diag["row_status"] = "unchanged_legacy"
                legacy_anomalies.extend(anomalies)
            else:
                fatal_diagnostics.extend(anomalies)

    if rows_with_data == 0:
        fatal_diagnostics.append(
            make_diagnostic("empty_dataset", "CSV has no rows with prize data")
        )

    expected_min_rows = previous_row_count
    if baseline_by_date is not None:
        if expected_min_rows is None:
            expected_min_rows = len(baseline_by_date)
        else:
            expected_min_rows = max(expected_min_rows, len(baseline_by_date))

    if expected_min_rows is not None and len(rows) < expected_min_rows:
        fatal_diagnostics.append(
            make_diagnostic(
                "row_count_decreased",
                f"Row count decreased: {expected_min_rows} → {len(rows)}. This suggests data loss.",
            )
        )

    if baseline_by_date is not None:
        missing_existing_dates = sorted(set(baseline_by_date.keys()) - set(seen_dates.keys()))
        if missing_existing_dates:
            sample = ", ".join(missing_existing_dates[:10])
            fatal_diagnostics.append(
                make_diagnostic(
                    "missing_existing_date",
                    f"Existing draw date(s) dropped from dataset ({len(missing_existing_dates)}): {sample}",
                )
            )

    if fatal_diagnostics:
        summary = fatal_diagnostics[0]["message"]
        if len(fatal_diagnostics) > 1:
            summary = f"{summary} ({len(fatal_diagnostics)} integrity error(s))"
        raise DataIntegrityError(summary, fatal_diagnostics)

    return {
        "row_count": len(rows),
        "date_range": (min_date, max_date),
        "latest_date": max_date,
        "legacy_anomalies": legacy_anomalies,
        "new_dates": sorted(new_dates),
        "changed_dates": sorted(changed_dates),
    }


def validate_csv_integrity(
    csv_path,
    previous_row_count=None,
    *,
    baseline_rows=None,
    baseline_csv_path=None,
    today=None,
):
    """Validate raw lottery CSV schema and data integrity."""
    rows = _load_raw_csv_rows(csv_path)
    effective_baseline = baseline_rows
    if effective_baseline is None and baseline_csv_path is not None:
        effective_baseline = _load_raw_csv_rows(baseline_csv_path)

    return validate_rows_integrity(
        rows,
        baseline_rows=effective_baseline,
        previous_row_count=previous_row_count,
        today=today,
    )


def validate_freshness(latest_date, max_age_days, *, today=None):
    """Raise if the newest draw is max_age_days old or older.

    Run this after fetching. Overdue data can still be valid, and fetching is what repairs it.
    """
    age = ((today or datetime.date.today()) - latest_date).days
    if age >= max_age_days:
        message = f"Newest draw {latest_date} is {age} days old, expected fewer than {max_age_days}"
        raise DataIntegrityError(message, [make_diagnostic("stale_data", message, date=latest_date.isoformat())])


def build_raw_multiset_from_rows(rows):
    """Build exact (date, prize_type, number) multiset and date set from validated raw rows."""
    multiset = Counter()
    dates = set()
    for row_number, row in enumerate(rows, start=2):
        draw_date = parse_strict_iso_date(row.get("date"), context=f"raw row {row_number} date")
        iso_date = draw_date.isoformat()
        dates.add(iso_date)
        for prize in PRIZE_ORDER:
            numbers = parse_raw_prize_cell(
                prize,
                row.get(prize, ""),
                draw_date=iso_date,
                row_number=row_number,
            )
            for num in numbers:
                multiset[(iso_date, prize, num)] += 1
    return multiset, dates


def build_raw_multiset(raw_csv_path):
    """Build exact (date, prize_type, number) multiset and date set from raw CSV file."""
    rows = _load_raw_csv_rows(raw_csv_path)
    return build_raw_multiset_from_rows(rows)


def _load_and_validate_looker_records(csv_path, *, today=None):
    if not Path(csv_path).exists():
        raise FileNotFoundError(f"Looker CSV file not found: {csv_path}")

    reference_today = today or datetime.date.today()

    with open_strict_csv(csv_path) as reader:
        if reader.fieldnames is None:
            raise DataIntegrityError(
                f"Looker CSV has no header: {csv_path}",
                [make_diagnostic("missing_header", f"Looker CSV has no header: {csv_path}")],
            )

        if list(reader.fieldnames) != LOOKER_FIELD_NAMES:
            raise DataIntegrityError(
                f"Looker CSV has wrong schema. Expected {LOOKER_FIELD_NAMES}, got {list(reader.fieldnames)}",
                [
                    make_diagnostic(
                        "wrong_schema",
                        f"Looker CSV wrong schema: expected {LOOKER_FIELD_NAMES}, got {list(reader.fieldnames)}",
                    )
                ],
            )

        rows = list(reader)

    if not rows:
        raise DataIntegrityError(
            "Looker CSV has no data rows",
            [make_diagnostic("empty_dataset", "Looker CSV has no data rows")],
        )

    fatal_diagnostics = []
    multiset = Counter()
    per_date_prizes = defaultdict(lambda: defaultdict(list))
    dates = set()

    for row_number, row in enumerate(rows, start=2):
        if None in row and row[None]:
            fatal_diagnostics.append(
                make_diagnostic(
                    "unexpected_column",
                    f"Looker row {row_number} has unexpected extra column values: {row[None]!r}",
                    row_number=row_number,
                )
            )
            continue

        raw_date = row.get("date")
        raw_prize = row.get("prize_type")
        raw_number = row.get("number")

        if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
            fatal_diagnostics.append(
                make_diagnostic(
                    "missing_date",
                    f"Looker row {row_number} missing date",
                    row_number=row_number,
                )
            )
            continue

        try:
            parsed_date = parse_strict_iso_date(raw_date, context=f"Looker row {row_number} date")
        except DataIntegrityError as exc:
            for diag in exc.diagnostics:
                diag["row_number"] = row_number
            fatal_diagnostics.extend(exc.diagnostics)
            continue

        iso_date = parsed_date.isoformat()
        if parsed_date > reference_today:
            fatal_diagnostics.append(
                make_diagnostic(
                    "future_date",
                    f"Looker row {row_number} has future date: {iso_date}",
                    date=iso_date,
                    row_number=row_number,
                )
            )
            continue

        if raw_prize is None or not isinstance(raw_prize, str) or not raw_prize.strip():
            fatal_diagnostics.append(
                make_diagnostic(
                    "missing_category",
                    f"Looker row {row_number} missing prize_type",
                    date=iso_date,
                    row_number=row_number,
                )
            )
            continue

        prize_type = raw_prize.strip()
        if prize_type not in PRIZE_COLUMNS:
            fatal_diagnostics.append(
                make_diagnostic(
                    "unknown_category",
                    f"Looker row {row_number} has unknown prize_type: '{prize_type}'",
                    date=iso_date,
                    category=prize_type,
                    row_number=row_number,
                )
            )
            continue

        try:
            validated_number = validate_prize_number(
                prize_type,
                raw_number,
                draw_date=iso_date,
                row_number=row_number,
            )
        except DataIntegrityError as exc:
            fatal_diagnostics.extend(exc.diagnostics)
            continue

        dates.add(iso_date)
        multiset[(iso_date, prize_type, validated_number)] += 1
        per_date_prizes[iso_date][prize_type].append(validated_number)

    if fatal_diagnostics:
        summary = fatal_diagnostics[0]["message"]
        if len(fatal_diagnostics) > 1:
            summary = f"{summary} ({len(fatal_diagnostics)} Looker validation error(s))"
        raise DataIntegrityError(summary, fatal_diagnostics)

    return len(rows), dates, multiset, per_date_prizes


def validate_raw_looker_parity(raw_csv_path, looker_csv_path, *, today=None):
    """Validate exact multiset parity between raw CSV and Looker-ready CSV."""
    raw_multiset, raw_dates = build_raw_multiset(raw_csv_path)
    looker_row_count, looker_dates, looker_multiset, _ = _load_and_validate_looker_records(
        looker_csv_path,
        today=today,
    )

    diagnostics = []

    missing_dates = sorted(raw_dates - looker_dates)
    extra_dates = sorted(looker_dates - raw_dates)
    if missing_dates:
        diagnostics.append(
            make_diagnostic(
                "parity_missing_date",
                f"Dates present in raw CSV but missing in Looker CSV ({len(missing_dates)}): {', '.join(missing_dates[:10])}",
            )
        )
    if extra_dates:
        diagnostics.append(
            make_diagnostic(
                "parity_extra_date",
                f"Dates present in Looker CSV but missing in raw CSV ({len(extra_dates)}): {', '.join(extra_dates[:10])}",
            )
        )

    missing_in_looker = raw_multiset - looker_multiset
    extra_in_looker = looker_multiset - raw_multiset

    for (iso_date, prize_type, number), diff_count in sorted(missing_in_looker.items()):
        diagnostics.append(
            make_diagnostic(
                "parity_missing_record",
                f"Missing in Looker CSV: number '{number}' (short by {diff_count}; "
                f"raw={raw_multiset[(iso_date, prize_type, number)]}, "
                f"looker={looker_multiset[(iso_date, prize_type, number)]})",
                date=iso_date,
                category=prize_type,
            )
        )

    for (iso_date, prize_type, number), diff_count in sorted(extra_in_looker.items()):
        diagnostics.append(
            make_diagnostic(
                "parity_extra_record",
                f"Unexpected extra in Looker CSV: number '{number}' (extra by {diff_count}; "
                f"raw={raw_multiset[(iso_date, prize_type, number)]}, "
                f"looker={looker_multiset[(iso_date, prize_type, number)]})",
                date=iso_date,
                category=prize_type,
            )
        )

    if diagnostics:
        raise DataIntegrityError(
            f"Raw-to-Looker multiset parity check failed ({len(diagnostics)} discrepancy/discrepancies)",
            diagnostics,
        )

    return {
        "raw_record_count": sum(raw_multiset.values()),
        "looker_record_count": looker_row_count,
        "unique_dates": len(raw_dates),
    }


def validate_looker_csv(
    csv_path,
    *,
    today=None,
    raw_csv_path=None,
    baseline_raw_rows=None,
    check_completeness=True,
):
    """Validate Looker-ready CSV schema, values, per-era completeness, and optional raw parity."""
    row_count, dates, multiset, per_date_prizes = _load_and_validate_looker_records(
        csv_path,
        today=today,
    )

    baseline_multisets_by_date = {}
    if baseline_raw_rows is not None:
        for base_row in baseline_raw_rows:
            base_date = (base_row.get("date") or "").strip()
            if not base_date:
                continue
            try:
                base_ms, _ = build_raw_multiset_from_rows([base_row])
            except DataIntegrityError:
                continue
            baseline_multisets_by_date[base_date] = base_ms

    fatal_diagnostics = []
    legacy_anomalies = []

    if check_completeness:
        for iso_date in sorted(dates):
            era = get_era_name(iso_date)
            expected_counts = get_expected_prize_counts(iso_date)
            date_prizes = per_date_prizes[iso_date]
            date_anomalies = []

            for prize in PRIZE_ORDER:
                actual_count = len(date_prizes.get(prize, []))
                expected_count = expected_counts[prize]
                if actual_count != expected_count:
                    if expected_count == 0 and actual_count > 0:
                        code = "unexpected_category_for_era"
                        msg = (
                            f"Looker category '{prize}' must be empty for {era} era, "
                            f"but found {actual_count} record(s)"
                        )
                    else:
                        code = "invalid_count"
                        msg = (
                            f"Looker category '{prize}' count mismatch for {era} era: "
                            f"expected {expected_count}, got {actual_count}"
                        )
                    date_anomalies.append(
                        make_diagnostic(code, msg, date=iso_date, category=prize)
                    )

            first_list = date_prizes.get("first", [])
            near1_list = date_prizes.get("near1", [])
            if len(first_list) == 1 and len(near1_list) == 2:
                expected_near1 = compute_expected_near1(first_list[0])
                if len(set(near1_list)) != 2 or set(near1_list) != expected_near1:
                    date_anomalies.append(
                        make_diagnostic(
                            "invalid_near1",
                            f"Looker near1 values {near1_list} do not match expected adjacent prizes "
                            f"{sorted(expected_near1)} for first prize '{first_list[0]}'",
                            date=iso_date,
                            category="near1",
                        )
                    )

            if date_anomalies:
                date_multiset = Counter(
                    {k: v for k, v in multiset.items() if k[0] == iso_date}
                )
                is_unchanged_legacy = (
                    iso_date in baseline_multisets_by_date
                    and date_multiset == baseline_multisets_by_date[iso_date]
                )
                if is_unchanged_legacy:
                    for diag in date_anomalies:
                        diag["row_status"] = "unchanged_legacy"
                    legacy_anomalies.extend(date_anomalies)
                else:
                    fatal_diagnostics.extend(date_anomalies)

    if fatal_diagnostics:
        summary = fatal_diagnostics[0]["message"]
        if len(fatal_diagnostics) > 1:
            summary = f"{summary} ({len(fatal_diagnostics)} Looker completeness error(s))"
        raise DataIntegrityError(summary, fatal_diagnostics)

    parity_info = None
    if raw_csv_path is not None:
        parity_info = validate_raw_looker_parity(raw_csv_path, csv_path, today=today)

    return {
        "row_count": row_count,
        "unique_dates": len(dates),
        "legacy_anomalies": legacy_anomalies,
        "parity": parity_info,
    }


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Validate Thai lottery CSV data integrity.")
    parser.add_argument("csv_path", help="Path to raw lottery_results.csv")
    parser.add_argument(
        "previous_row_count",
        nargs="?",
        type=int,
        default=None,
        help="Optional previous row count floor",
    )
    parser.add_argument(
        "--looker",
        dest="looker_path",
        default=None,
        help="Optional Looker CSV path to validate with multiset parity",
    )
    parser.add_argument(
        "--baseline",
        dest="baseline_path",
        default=None,
        help="Optional baseline raw CSV path to distinguish unchanged legacy anomalies",
    )

    parser.add_argument(
        "--max-age-days",
        type=int,
        default=None,
        help="Fail if the newest draw is this many days old or older",
    )

    args = parser.parse_args()

    try:
        validate_csv_schema(args.csv_path)
        info = validate_csv_integrity(
            args.csv_path,
            args.previous_row_count,
            baseline_csv_path=args.baseline_path,
        )
        print(
            f"✅ CSV valid: {info['row_count']} rows, "
            f"dates {info['date_range'][0]} to {info['date_range'][1]}"
        )
        if info["legacy_anomalies"]:
            print(
                f"ℹ️ Unchanged legacy anomalies preserved: {len(info['legacy_anomalies'])}"
            )

        if args.looker_path:
            baseline_rows = _load_raw_csv_rows(args.baseline_path) if args.baseline_path else None
            looker_info = validate_looker_csv(
                args.looker_path,
                raw_csv_path=args.csv_path,
                baseline_raw_rows=baseline_rows,
            )
            print(
                f"✅ Looker CSV & multiset parity valid: {looker_info['row_count']} records "
                f"across {looker_info['unique_dates']} dates"
            )

        if args.max_age_days is not None:
            validate_freshness(info["latest_date"], args.max_age_days)
            print(f"✅ Newest draw {info['latest_date']} is less than {args.max_age_days} days old")
    except Exception as e:
        print(f"❌ Validation failed: {e}")
        sys.exit(1)
