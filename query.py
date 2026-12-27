import argparse
import csv
import datetime
import io
import os
from pathlib import Path
import time

try:
    import requests
except ImportError:
    requests = None

from atomic_files import replace_file, write_staged_copy
from draw_dates import KNOWN_SHIFTS, get_draw_dates
from validators import (
    DataIntegrityError,
    FIELD_NAMES,
    PRIZE_COLUMNS,
    PRIZE_ORDER,
    PRIZE_WIDTHS,
    get_era_name,
    get_expected_prize_counts,
    make_diagnostic,
    parse_strict_iso_date,
    validate_csv_integrity,
    validate_csv_schema,
    validate_draw_row,
    validate_looker_csv,
    validate_prize_number,
    validate_rows_integrity,
)

LOTTERY_RESULTS_FILE = "lottery_results.csv"
LOOKER_RESULTS_FILE = "lottery_results_looker_ready.csv"
LOTTERY_START_DATE = "2010-03-01"
API_URL = "https://www.glo.or.th/api/checking/getLotteryResult"
RECOVERY_LOOKBACK_DAYS = 45
CONNECT_TIMEOUT_SECONDS = 4
READ_TIMEOUT_SECONDS = 12
REQUEST_RETRIES = 3
REQUEST_RETRY_DELAY_SECONDS = 2
MIN_DAILY_DRAWS = 2  # At least first and second prize per draw


def parse_iso_date(value):
    return parse_strict_iso_date(value, context="CLI date")


def is_missing_draw(date, known_dates):
    """Return True if a scheduled date has no saved draw, on that date or its known shifted date."""
    return date not in known_dates and KNOWN_SHIFTS.get(date) not in known_dates


def get_pending_draw_dates(latest_known_date, end_date=None, *, known_dates=None):
    """List scheduled dates to request.

    With known_dates, this includes gaps inside the lookback window as well as dates after the
    latest known draw, so a date reported as unpublished is requested again later.
    """
    end_date = end_date or datetime.date.today()

    if latest_known_date:
        recovery_window_start = latest_known_date - datetime.timedelta(days=RECOVERY_LOOKBACK_DAYS)
        start_date_obj = datetime.datetime.strptime(LOTTERY_START_DATE, "%Y-%m-%d").date()
        start_date = max(start_date_obj, recovery_window_start).strftime("%Y-%m-%d")
        candidate_dates = get_draw_dates(start_date, end_date)
        return [
            date
            for date in candidate_dates
            if date > latest_known_date
            or (known_dates is not None and is_missing_draw(date, known_dates))
        ]

    return get_draw_dates(LOTTERY_START_DATE, end_date)


def parse_lottery_date(value):
    try:
        return parse_strict_iso_date(value)
    except DataIntegrityError:
        return None


def read_local_lottery_data(filename=LOTTERY_RESULTS_FILE):
    if not os.path.exists(filename):
        return []

    validate_csv_schema(filename)

    rows = []
    with open(filename, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row_number, row in enumerate(reader, start=2):
            if None in row and row[None]:
                raise DataIntegrityError(
                    f"Local CSV row {row_number} has unexpected extra columns: {row[None]!r}",
                    [
                        make_diagnostic(
                            "unexpected_column",
                            f"Unexpected extra column values: {row[None]!r}",
                            row_number=row_number,
                        )
                    ],
                )

            draw_date = parse_strict_iso_date(
                row.get("date"),
                context=f"local CSV row {row_number} date",
            )
            normalized_row = {
                field: "" if row.get(field) is None else str(row.get(field)).strip()
                for field in FIELD_NAMES
            }
            normalized_row["date"] = draw_date.isoformat()
            rows.append(normalized_row)
    return rows


def get_latest_local_draw_date(rows):
    latest = None
    for row in rows:
        row_date = parse_lottery_date(row.get("date"))
        if row_date and (latest is None or row_date > latest):
            latest = row_date
    return latest


def sanitize_number(value):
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


def require_row_fields(row):
    missing = [field for field in FIELD_NAMES if field not in row]
    if missing:
        raise DataIntegrityError(
            f"Missing required lottery columns: {', '.join(missing)}",
            [make_diagnostic("missing_category", f"Missing required columns: {', '.join(missing)}")],
        )
    return row


def normalize_prize_value(prize_name, value, *, draw_date=None):
    """Strictly validate a prize value string, preserving leading zeros and rejecting malformed values."""
    return validate_prize_number(prize_name, value, draw_date=draw_date)


def _coerce_expected_date(expected_date):
    if expected_date is None:
        return None
    if isinstance(expected_date, datetime.datetime):
        return expected_date.date()
    if isinstance(expected_date, datetime.date):
        return expected_date
    return parse_strict_iso_date(expected_date, context="expected draw date")


def is_success_envelope(payload):
    """Return True only when the API explicitly reports success and nothing contradicts it.

    Requires statusCode 200 and a status of True, at the top level or inside response.
    """
    if not isinstance(payload, dict):
        return False
    status_code = payload.get("statusCode")
    if isinstance(status_code, bool) or status_code != 200:
        return False

    response = payload.get("response")
    levels = [payload, response] if isinstance(response, dict) else [payload]
    if any(level.get(key) for level in levels for key in ("error", "errors")):
        return False
    statuses = [level["status"] for level in levels if "status" in level]
    return bool(statuses) and all(status is True for status in statuses)


def is_unpublished_draw_response(payload, expected_date=None):
    """Return True only when a successful API reply explicitly has no draw for expected_date.

    Error replies, missing keys, wrong/missing draw dates, unknown categories and malformed
    structures return False, so callers retry and reject them instead of skipping the draw.
    """
    if not is_success_envelope(payload) or "response" not in payload:
        return False

    response = payload["response"]
    if response is None:
        return True
    if not isinstance(response, dict) or "result" not in response:
        return False

    result = response["result"]
    if result is None:
        return True
    if not isinstance(result, dict):
        return False

    # If result is a dict, draw identity must still match before treating empty data as unpublished.
    raw_date = result.get("date")
    if raw_date is None:
        return False
    try:
        parsed_date = parse_strict_iso_date(raw_date, context="API response draw date")
    except DataIntegrityError:
        return False

    expected_obj = _coerce_expected_date(expected_date)
    if expected_obj is not None and parsed_date != expected_obj:
        return False

    if "data" not in result:
        return False
    data = result["data"]
    if data is None:
        return True
    if not isinstance(data, dict):
        return False

    if set(data.keys()) - PRIZE_COLUMNS:
        return False

    for prize_payload in data.values():
        if prize_payload is None:
            continue
        if not isinstance(prize_payload, dict):
            return False
        numbers = prize_payload.get("number")
        if numbers is None:
            continue
        if not isinstance(numbers, list):
            return False
        if len(numbers) > 0:
            return False

    return True


def inspect_lottery_response(payload, expected_date=None, *, today=None):
    """Strictly validate an API response payload and extract a complete normalized draw dict.

    Validates:
    - envelope status and structure
    - draw identity (`response.result.date` present, valid ISO, not future, matches `expected_date`)
    - known categories only and required per-era categories present
    - strict ASCII digits and exact widths preserving leading zeros (no silent zfill or truncation)
    - exact multiplicity preserved (no silent deduplication of repeated winning numbers)
    - per-era prize completeness and near1 adjacency
    """
    reference_today = today or datetime.date.today()
    expected_obj = _coerce_expected_date(expected_date)
    expected_label = expected_obj.isoformat() if expected_obj else None

    if not isinstance(payload, dict):
        raise DataIntegrityError(
            f"API response payload must be a dict, got {type(payload).__name__}",
            [make_diagnostic("invalid_response", "API payload is not a JSON object", date=expected_label)],
        )

    if "statusCode" in payload and payload["statusCode"] != 200:
        raise DataIntegrityError(
            f"API response returned non-200 statusCode: {payload['statusCode']!r}",
            [make_diagnostic("invalid_response", f"Non-200 statusCode: {payload['statusCode']!r}", date=expected_label)],
        )

    response = payload.get("response")
    if not isinstance(response, dict):
        raise DataIntegrityError(
            "API response missing 'response' object",
            [make_diagnostic("invalid_response", "Missing or invalid 'response' object", date=expected_label)],
        )

    if "status" in response and response["status"] is not True:
        raise DataIntegrityError(
            f"API response status is not True: {response['status']!r}",
            [make_diagnostic("invalid_response", f"Response status is {response['status']!r}", date=expected_label)],
        )

    result = response.get("result")
    if not isinstance(result, dict):
        raise DataIntegrityError(
            "API response missing 'response.result' object",
            [make_diagnostic("invalid_response", "Missing or invalid 'response.result' object", date=expected_label)],
        )

    raw_date = result.get("date")
    if raw_date is None or (isinstance(raw_date, str) and not raw_date.strip()):
        raise DataIntegrityError(
            f"Missing draw date in API response (requested {expected_label or 'unspecified'})",
            [
                make_diagnostic(
                    "missing_date",
                    f"API response missing 'response.result.date' (requested {expected_label or 'unspecified'})",
                    date=expected_label,
                )
            ],
        )

    parsed_date = parse_strict_iso_date(raw_date, context="API response draw date")
    iso_date = parsed_date.isoformat()

    if parsed_date > reference_today:
        raise DataIntegrityError(
            f"API response draw date {iso_date} is in the future (today={reference_today.isoformat()})",
            [make_diagnostic("future_date", f"Future draw date in API response: {iso_date}", date=iso_date)],
        )

    if expected_obj is not None and parsed_date != expected_obj:
        raise DataIntegrityError(
            f"Draw identity mismatch: requested {expected_label}, API response returned {iso_date}",
            [
                make_diagnostic(
                    "draw_identity_mismatch",
                    f"Requested draw date {expected_label}, but API response returned {iso_date}",
                    date=iso_date,
                )
            ],
        )

    data = result.get("data")
    if not isinstance(data, dict):
        raise DataIntegrityError(
            f"API response missing 'response.result.data' object for {iso_date}",
            [make_diagnostic("invalid_response", "Missing or invalid 'response.result.data' object", date=iso_date)],
        )

    diagnostics = []
    unknown_categories = sorted(k for k in data.keys() if k not in PRIZE_COLUMNS)
    for category in unknown_categories:
        diagnostics.append(
            make_diagnostic(
                "unknown_category",
                f"Unknown prize category '{category}' in API response",
                date=iso_date,
                category=str(category),
            )
        )

    expected_counts = get_expected_prize_counts(parsed_date)
    era = get_era_name(parsed_date)
    extracted_prizes = {}

    for prize in PRIZE_ORDER:
        expected_count = expected_counts[prize]

        if prize not in data or data[prize] is None:
            if expected_count == 0:
                extracted_prizes[prize] = ""
            else:
                diagnostics.append(
                    make_diagnostic(
                        "missing_category",
                        f"Missing required prize category '{prize}' for {era} era (expected {expected_count} numbers)",
                        date=iso_date,
                        category=prize,
                    )
                )
                extracted_prizes[prize] = ""
            continue

        prize_payload = data[prize]
        if not isinstance(prize_payload, dict):
            diagnostics.append(
                make_diagnostic(
                    "conversion_error",
                    f"Prize category '{prize}' payload must be a dict, got {type(prize_payload).__name__}",
                    date=iso_date,
                    category=prize,
                )
            )
            extracted_prizes[prize] = ""
            continue

        prize_numbers = prize_payload.get("number")
        if prize_numbers is None:
            if expected_count == 0:
                extracted_prizes[prize] = ""
            else:
                diagnostics.append(
                    make_diagnostic(
                        "invalid_count",
                        f"Prize category '{prize}' has null 'number' list for {era} era (expected {expected_count})",
                        date=iso_date,
                        category=prize,
                    )
                )
                extracted_prizes[prize] = ""
            continue

        if not isinstance(prize_numbers, list):
            diagnostics.append(
                make_diagnostic(
                    "conversion_error",
                    f"Prize category '{prize}' 'number' field must be a list, got {type(prize_numbers).__name__}",
                    date=iso_date,
                    category=prize,
                )
            )
            extracted_prizes[prize] = ""
            continue

        validated_numbers = []
        for idx, number_entry in enumerate(prize_numbers, start=1):
            if not isinstance(number_entry, dict) or "value" not in number_entry:
                diagnostics.append(
                    make_diagnostic(
                        "conversion_error",
                        f"Entry #{idx} in '{prize}' must be a dict containing 'value', got {number_entry!r}",
                        date=iso_date,
                        category=prize,
                    )
                )
                continue

            try:
                validated_numbers.append(
                    normalize_prize_value(prize, number_entry["value"], draw_date=iso_date)
                )
            except DataIntegrityError as exc:
                diagnostics.extend(exc.diagnostics)

        # Preserve exact multiplicity (do not deduplicate) and sort lexicographically for determinism.
        validated_numbers.sort()
        extracted_prizes[prize] = ",".join(validated_numbers)

    if diagnostics:
        raise DataIntegrityError(
            f"API response validation failed for draw {iso_date} ({len(diagnostics)} issue(s))",
            diagnostics,
        )

    candidate_row = {"date": iso_date, **extracted_prizes}
    validate_draw_row(candidate_row, today=reference_today, row_status="new")
    return parsed_date, extracted_prizes


def validate_lottery_response(payload, expected_date=None, *, today=None):
    try:
        inspect_lottery_response(payload, expected_date=expected_date, today=today)
        return True
    except DataIntegrityError:
        return False


def fetch_lottery_result(date):
    """Return the validated payload for date, or None only if the API says it is unpublished.

    Raises DataIntegrityError when every attempt fails, so a failure is never read as "no draw".
    """
    if requests is None:
        raise ModuleNotFoundError(
            "No module named 'requests'. Network fetching requires the 'requests' package."
        )

    headers = {
        "Accept": "application/json",
        "User-Agent": "ThaiLotteryBot/1.0",
    }
    data = {
        "date": date.strftime("%d"),
        "month": date.strftime("%m"),
        "year": str(date.year),
    }

    last_error = None
    for attempt in range(1, REQUEST_RETRIES + 1):
        try:
            response = requests.post(
                API_URL,
                json=data,
                headers=headers,
                timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
            )
            response.raise_for_status()
            json_response = response.json()
            if is_unpublished_draw_response(json_response, expected_date=date):
                print(f"ℹ️ No published draw returned by API for {date}")
                return None

            try:
                inspect_lottery_response(json_response, expected_date=date)
                return json_response
            except DataIntegrityError as err:
                print(
                    f"⚠️ Invalid response for {date} (attempt {attempt}/{REQUEST_RETRIES}): {err}"
                )
                if attempt < REQUEST_RETRIES:
                    time.sleep(REQUEST_RETRY_DELAY_SECONDS * attempt)
                    continue
                raise
        except DataIntegrityError:
            raise
        except Exception as error:
            last_error = str(error)
            print(f"⚠️ Fetch attempt {attempt}/{REQUEST_RETRIES} for {date} failed: {error}")
            if attempt < REQUEST_RETRIES:
                time.sleep(REQUEST_RETRY_DELAY_SECONDS * attempt)

    message = f"Failed to fetch {date} after {REQUEST_RETRIES} attempts: {last_error}"
    raise DataIntegrityError(message, [make_diagnostic("fetch_failed", message, date=date.isoformat())])


def extract_lottery_data(lottery_result, expected_date=None, *, today=None):
    """Validate and extract prize strings from a GLO API response payload."""
    _, extracted_prizes = inspect_lottery_response(
        lottery_result,
        expected_date=expected_date,
        today=today,
    )
    return extracted_prizes


def has_any_numbers(extracted_data):
    return any(bool(value) for value in extracted_data.values())


def coerce_and_sort_rows(raw_rows):
    if not raw_rows:
        return []

    normalized = []
    for row in raw_rows:
        normalized_row = {field: "" for field in FIELD_NAMES}
        for field in FIELD_NAMES:
            value = row.get(field, "")
            normalized_row[field] = "" if value is None else str(value).strip()

        draw_date = parse_strict_iso_date(normalized_row["date"], context="row date")
        normalized_row["date"] = draw_date.isoformat()

        require_row_fields(normalized_row)
        normalized.append(normalized_row)

    return sorted(normalized, key=lambda row: row["date"])


def validate_dataset(rows, existing_rows, *, today=None):
    if not rows:
        raise DataIntegrityError(
            "Dataset is empty",
            [make_diagnostic("empty_dataset", "Dataset is empty")],
        )

    baseline = existing_rows if existing_rows else None
    previous_count = len(existing_rows) if existing_rows else 0
    return validate_rows_integrity(
        rows,
        baseline_rows=baseline,
        previous_row_count=previous_count,
        today=today,
    )


def apply_draw_update(all_data, requested_date, payload, *, today=None):
    """Validate an API payload and apply it to all_data only if valid.

    If the payload fails validation, all_data is left untouched (preserving any existing valid row)
    and DataIntegrityError is raised with diagnostics.
    """
    date_key = _coerce_expected_date(requested_date).isoformat()
    had_existing = date_key in all_data
    existing_snapshot = dict(all_data[date_key]) if had_existing else None

    try:
        extracted_data = extract_lottery_data(
            payload,
            expected_date=requested_date,
            today=today,
        )
    except DataIntegrityError as exc:
        if had_existing:
            # Guarantee existing valid row in all_data remains untouched.
            all_data[date_key] = existing_snapshot
            preserved_note = f"Preserved existing row for {date_key}; rejected invalid replacement"
            raise DataIntegrityError(
                f"{preserved_note}: {exc.diagnostics[0]['message'] if exc.diagnostics else exc}",
                exc.diagnostics,
            ) from exc
        raise

    all_data[date_key] = {"date": date_key, **extracted_data}
    return all_data[date_key]


# Collect all the data for the dates
def collect_all_data(
    start_date=None,
    end_date=None,
    overwrite_existing=False,
    *,
    filename=None,
    today=None,
    sleep_seconds=1,
):
    target_file = filename or LOTTERY_RESULTS_FILE
    existing_data = read_local_lottery_data(target_file)
    latest_known_date = get_latest_local_draw_date(existing_data)

    all_data = {row["date"]: dict(row) for row in existing_data if row.get("date")}
    known_dates = {parse_lottery_date(date) for date in all_data}
    reference_today = today or datetime.date.today()
    reference_date = end_date or reference_today

    if start_date is not None:
        draw_dates = get_draw_dates(start_date, reference_date)
        if not overwrite_existing:
            skipped_range = [date for date in draw_dates if not is_missing_draw(date, known_dates)]
            draw_dates = [date for date in draw_dates if is_missing_draw(date, known_dates)]
            if skipped_range:
                skipped_start = skipped_range[0].isoformat()
                skipped_end = skipped_range[-1].isoformat()
                print(
                    f"⚠️ Manual range includes already-known dates from {skipped_start} to {skipped_end} "
                    f"({len(skipped_range)} rows skipped)."
                )
                print("   Use --overwrite-existing to refresh them too.")
        source_note = "manual-range"
    else:
        draw_dates = get_pending_draw_dates(latest_known_date, reference_date, known_dates=known_dates)
        source_note = "incremental"

    if not draw_dates:
        print(
            f"ℹ️ No draw dates to process from {source_note} source; "
            f"keeping {len(all_data)} cached rows."
        )
        final_rows = coerce_and_sort_rows([row for row in all_data.values()])
        if final_rows:
            validate_dataset(final_rows, existing_data, today=reference_today)
        return final_rows

    successfully_added = False
    rejection_diagnostics = []

    for date in draw_dates:
        try:
            result = fetch_lottery_result(date)
        except DataIntegrityError as err:
            # Keep checking the other dates so one run reports every problem.
            result = None
            rejection_diagnostics.extend(
                {**diagnostic, "date": diagnostic.get("date") or date.isoformat()}
                for diagnostic in err.diagnostics
            )
            print(f"❌ No usable reply for {date}: {err}")
        if result is not None:
            if is_unpublished_draw_response(result, expected_date=date):
                print(f"⚠️ No draw numbers returned for {date}; preserving existing data")
            else:
                try:
                    apply_draw_update(all_data, date, result, today=reference_today)
                    successfully_added = True
                except DataIntegrityError as err:
                    rejection_diagnostics.extend(err.diagnostics)
                    print(f"❌ Rejected draw payload for {date}: {err}")
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)  # Be polite to the server

    if rejection_diagnostics:
        raise DataIntegrityError(
            f"Rejected {len(rejection_diagnostics)} integrity violation(s) during draw collection; "
            "existing valid rows were preserved and promotion was aborted so that no draw is skipped. "
            "If a scheduled date had no draw because of a holiday, add it to KNOWN_SHIFTS in draw_dates.py.",
            rejection_diagnostics,
        )

    if not all_data:
        raise RuntimeError(
            f"❌ Fatal: No rows were saved from API for any pending date through {reference_date.isoformat()}. "
            "Unable to proceed without data. Existing lottery_results.csv will remain unchanged by this failed sync."
        )

    if not successfully_added:
        print("ℹ️ No new draw dates were successfully fetched; using existing cached rows.")

    for date in draw_dates:
        if date.isoformat() not in all_data:
            print(
                f"⚠️ Scheduled draw {date} is still missing. It is requested again until it is more than "
                f"{RECOVERY_LOOKBACK_DAYS} days older than the latest saved draw; after that use --start-date."
            )

    coalesced_rows = [all_data[key] for key in sorted(all_data)]
    final_rows = coerce_and_sort_rows(coalesced_rows)

    validate_dataset(final_rows, existing_data, today=reference_today)
    return final_rows


def serialize_raw_rows(data):
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=FIELD_NAMES)
    writer.writeheader()
    writer.writerows(data)
    return output.getvalue()


def _stage_and_validate_outputs(
    data,
    raw_filename,
    looker_filename,
    *,
    existing_rows=None,
    today=None,
    stage_looker=True,
):
    from query_locker import build_looker_records, serialize_looker_records

    raw_path = Path(raw_filename)
    baseline_rows = existing_rows
    if baseline_rows is None and raw_path.exists():
        baseline_rows = read_local_lottery_data(str(raw_path))

    coerced_rows = coerce_and_sort_rows(data)
    raw_validation = validate_dataset(coerced_rows, baseline_rows or [], today=today)
    raw_serialized = serialize_raw_rows(coerced_rows)

    temp_raw = None
    temp_looker = None
    looker_serialized = None
    looker_validation = None

    try:
        temp_raw = write_staged_copy(raw_path, raw_serialized)

        validate_csv_schema(temp_raw)
        raw_validation = validate_csv_integrity(
            temp_raw,
            previous_row_count=len(baseline_rows) if baseline_rows else 0,
            baseline_rows=baseline_rows if baseline_rows else None,
            today=today,
        )

        if stage_looker:
            looker_records, _ = build_looker_records(
                temp_raw,
                baseline_rows=baseline_rows if baseline_rows else None,
                today=today,
            )
            looker_serialized = serialize_looker_records(looker_records)

            looker_path = Path(looker_filename) if looker_filename else raw_path.parent / LOOKER_RESULTS_FILE
            temp_looker = write_staged_copy(looker_path, looker_serialized)

            looker_validation = validate_looker_csv(
                temp_looker,
                today=today,
                raw_csv_path=temp_raw,
                baseline_raw_rows=baseline_rows if baseline_rows else None,
            )

        return (
            temp_raw,
            raw_serialized.encode("utf-8"),
            temp_looker,
            looker_serialized.encode("utf-8") if looker_serialized is not None else None,
            raw_validation,
            looker_validation,
        )
    except Exception:
        for path in (temp_raw, temp_looker):
            if path and os.path.exists(path):
                os.remove(path)
        raise


# Save the collected data to a CSV file
def save_to_csv(
    data,
    filename=LOTTERY_RESULTS_FILE,
    *,
    existing_rows=None,
    today=None,
    validate_looker_conversion=True,
):
    """Validate, dry-run Looker conversion & parity, and atomically save raw lottery CSV."""
    temp_raw, raw_bytes, temp_looker, _, raw_validation, _ = _stage_and_validate_outputs(
        data,
        raw_filename=filename,
        looker_filename=None,
        existing_rows=existing_rows,
        today=today,
        stage_looker=validate_looker_conversion,
    )

    try:
        if temp_looker and os.path.exists(temp_looker):
            os.remove(temp_looker)
            temp_looker = None

        raw_path = Path(filename)
        if raw_path.exists() and raw_path.read_bytes() == raw_bytes:
            print("ℹ️ lottery_results.csv is already current; skipping write.")
            os.remove(temp_raw)
            temp_raw = None
            return raw_validation

        replace_file(temp_raw, filename)
        temp_raw = None
        return raw_validation
    finally:
        for path in (temp_raw, temp_looker):
            if path and os.path.exists(path):
                os.remove(path)


def promote_lottery_outputs(
    data,
    raw_filename=LOTTERY_RESULTS_FILE,
    looker_filename=LOOKER_RESULTS_FILE,
    *,
    existing_rows=None,
    today=None,
):
    """Stage, validate (including raw-to-Looker multiset parity), and promote both CSVs.

    If any validation or conversion check fails, neither output file is modified and both retain
    their exact pre-run content and SHA-256 hashes. Each file is replaced atomically, raw first; the
    pair is not, so an OS error on the second replacement leaves new raw data beside the old Looker file.
    """
    (
        temp_raw,
        raw_bytes,
        temp_looker,
        looker_bytes,
        raw_validation,
        looker_validation,
    ) = _stage_and_validate_outputs(
        data,
        raw_filename=raw_filename,
        looker_filename=looker_filename,
        existing_rows=existing_rows,
        today=today,
        stage_looker=True,
    )

    try:
        raw_path = Path(raw_filename)
        if raw_path.exists() and raw_path.read_bytes() == raw_bytes:
            os.remove(temp_raw)
            temp_raw = None
        else:
            replace_file(temp_raw, raw_filename)
            temp_raw = None

        looker_path = Path(looker_filename)
        if looker_path.exists() and looker_path.read_bytes() == looker_bytes:
            os.remove(temp_looker)
            temp_looker = None
        else:
            replace_file(temp_looker, looker_filename)
            temp_looker = None

        return {
            "raw": raw_validation,
            "looker": looker_validation,
        }
    finally:
        for path in (temp_raw, temp_looker):
            if path and os.path.exists(path):
                os.remove(path)


# Run the script
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fetch and refresh Thai lottery results.")
    parser.add_argument(
        "--start-date",
        dest="start_date",
        type=parse_iso_date,
        help="Optional YYYY-MM-DD date to start fetching (manual backfill/re-sync window)",
    )
    parser.add_argument(
        "--end-date",
        dest="end_date",
        type=parse_iso_date,
        help="Optional YYYY-MM-DD date to stop fetching (manual backfill/re-sync window)",
    )
    parser.add_argument(
        "--overwrite-existing",
        action="store_true",
        help="Overwrite rows that already exist in the requested date range",
    )
    args = parser.parse_args()

    if args.start_date and args.end_date and args.start_date > args.end_date:
        raise ValueError("start-date must be before or equal to end-date")

    if args.start_date and args.start_date > datetime.date.today():
        raise ValueError("start-date cannot be in the future")

    if args.end_date and args.end_date > datetime.date.today():
        print("⚠️ end-date is in the future. Clamping to today's date.")
        args.end_date = datetime.date.today()

    data = collect_all_data(
        start_date=args.start_date,
        end_date=args.end_date,
        overwrite_existing=args.overwrite_existing,
    )
    save_to_csv(data)
    print("✅ Done! Data saved to lottery_results.csv")
