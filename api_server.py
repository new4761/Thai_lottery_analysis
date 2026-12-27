"""
Optional reporting and generator API server for Thai lottery data.

Runs using only the Python standard library (PEP 3333 WSGI callable + built-in
threaded HTTP server), so it starts and imports without optional third-party
web frameworks while remaining compatible with WSGI servers such as gunicorn.

Usage:
    python api_server.py

Endpoints:
    GET /health        - Liveness check (always 200 while process is running; never reads data)
    GET /health/live   - Liveness alias
    GET /ready         - Data readiness check (200 when snapshot is valid & ready, 503 otherwise)
    GET /health/ready  - Readiness alias
    GET /api/info      - Generator modes, dataset overview, sample window, and snapshot metadata
    GET /api/history   - Hot/cold numbers from the active sample window
    GET /api/stats     - Prize distribution, temporal, and holiday stats from the active sample window
    GET /api/today     - Today's Thai holiday/cultural context
    GET /api/generate  - Generate numbers (?mode=pure|driven|thai) using the active snapshot sample
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, replace
import datetime
import hashlib
from http import HTTPStatus
import io
import json
import os
from pathlib import Path
import re
from socketserver import ThreadingMixIn
import stat
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from data_analysis import LotteryDataAnalysis
from lottery_generator import LotteryGenerator
from thai_context import get_event_context, is_holiday


PRIZE_FIELDS: Tuple[str, ...] = (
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
REQUIRED_COLUMNS: frozenset[str] = frozenset({"date", *PRIZE_FIELDS})

# Raw dataset contract. This must accept and reject the same files as
# validators.validate_csv_integrity() from issue #19 (without a baseline), which
# therefore also needs strict CSV quoting. The test suite compares the two
# whenever that validator is available.
ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
PRIZE_WIDTHS: Dict[str, int] = {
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
# GLO prize reform: last3f was introduced and last3b went from 4 to 2 numbers.
POST_2015_ERA_START = datetime.date(2015, 9, 1)
POST_2015_PRIZE_COUNTS: Dict[str, int] = {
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
PRE_2015_PRIZE_COUNTS: Dict[str, int] = {**POST_2015_PRIZE_COUNTS, "last3f": 0, "last3b": 4}

STATS_PRIZE_FIELDS: Tuple[str, ...] = ("first", "second", "last2")
VALID_REFRESH_POLICIES: frozenset[str] = frozenset({"ttl", "pinned"})
DEFAULT_REFRESH_POLICY = "ttl"
DEFAULT_REFRESH_INTERVAL_SECONDS = 3600
MAX_REFRESH_INTERVAL_SECONDS = 86400
# Upper bound on the wait before re-reading the source after a failed load.
FAILED_LOAD_RETRY_SECONDS = 5
DEGRADED_STATUS_BY_ERROR_KIND: Dict[Optional[str], str] = {
    "missing": "degraded_missing_source",
    "unreadable": "degraded_unreadable_source",
    "malformed": "degraded_malformed_replacement",
    "internal": "degraded_load_error",
}
DEFAULT_WINDOW_YEARS = 3
MAX_WINDOW_YEARS = 100
DEFAULT_CSV_FILENAME = "lottery_results.csv"

AVAILABLE_ENDPOINTS_MESSAGE = (
    "Available endpoints: /health, /ready, /api/info, /api/history, "
    "/api/stats, /api/today, /api/generate"
)


class SnapshotLoadError(ValueError):
    """Raised when a dataset CSV snapshot cannot be read or validated."""


@dataclass(frozen=True)
class DatasetSnapshot:
    """Immutable validated lottery dataset snapshot and consistent sample views."""

    version: str
    sha256: str
    source: str
    source_mtime: str
    source_size: int
    loaded_at: str
    total_draws: int
    start_date: datetime.date
    end_date: datetime.date
    years_covered: int
    window_years: int
    sample_start_date: datetime.date
    sample_end_date: datetime.date
    sample_draw_count: int
    period_label: str
    all_draws: Tuple[Dict[str, str], ...]
    sample_draws: Tuple[Dict[str, str], ...]
    hot_cold_raw: Dict[str, Dict[str, Any]]
    history_data: Dict[str, Dict[str, Any]]
    stats_prize_analysis: Dict[str, Dict[str, Any]]
    stats_temporal: Dict[str, Any]
    stats_holidays: Dict[str, int]


@dataclass(frozen=True)
class SnapshotState:
    """Point-in-time snapshot state returned atomically to request handlers."""

    snapshot: Optional[DatasetSnapshot]
    refresh_policy: str
    refresh_interval_seconds: int
    max_data_age_days: Optional[int]
    last_checked_at: Optional[str]
    reload_error: Optional[str]
    last_reload_failed_at: Optional[str]
    data_status: str
    ready: bool
    stale: bool
    degraded: bool
    reason: Optional[str]
    latest_draw_age_days: Optional[int]
    refresh_due: bool
    cache_seconds: int

    def to_metadata(self) -> Optional[Dict[str, Any]]:
        """Serialize snapshot metadata for additive API responses."""
        if self.snapshot is None:
            return None
        snap = self.snapshot
        return {
            "version": snap.version,
            "sha256": snap.sha256,
            "source": snap.source,
            "total_draws": snap.total_draws,
            "start_date": snap.start_date.isoformat(),
            "end_date": snap.end_date.isoformat(),
            "latest_draw_age_days": self.latest_draw_age_days,
            "sample": {
                "policy": f"trailing_{snap.window_years}_years",
                "window_years": snap.window_years,
                "start_date": snap.sample_start_date.isoformat(),
                "end_date": snap.sample_end_date.isoformat(),
                "draw_count": snap.sample_draw_count,
                "period": snap.period_label,
            },
            "refresh_policy": self.refresh_policy,
            "refresh_interval_seconds": self.refresh_interval_seconds,
            "pinned": self.refresh_policy == "pinned",
            "loaded_at": snap.loaded_at,
            "last_checked_at": self.last_checked_at,
            "source_mtime": snap.source_mtime,
            "stale": self.stale,
            "degraded": self.degraded,
            "data_status": self.data_status,
            "reload_error": self.reload_error,
            "last_reload_failed_at": self.last_reload_failed_at,
        }


@dataclass(frozen=True)
class _LoadRecord:
    """Outcome of the latest completed load, published by replacing the whole record."""

    snapshot: Optional[DatasetSnapshot] = None
    last_checked_at: Optional[str] = None
    reload_error: Optional[str] = None
    reload_error_kind: Optional[str] = None
    last_reload_failed_at: Optional[str] = None
    # Monotonic time of the next source read, or None to never read again.
    next_load_at: Optional[float] = float("-inf")


def _utc_now_iso(wall_clock: Callable[[], datetime.datetime]) -> str:
    now = wall_clock()
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)
    else:
        now = now.astimezone(datetime.timezone.utc)
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _source_mtime_iso(stat_result: os.stat_result) -> str:
    modified = datetime.datetime.fromtimestamp(stat_result.st_mtime, tz=datetime.timezone.utc)
    return _utc_now_iso(lambda: modified)


def _build_analysis_from_draws(
    draws: Iterable[Dict[str, str]],
    csv_path: str,
) -> LotteryDataAnalysis:
    """Create a LotteryDataAnalysis view over pre-validated draws without disk I/O."""
    analysis = LotteryDataAnalysis.__new__(LotteryDataAnalysis)
    analysis.csv_path = csv_path
    analysis.draws = [dict(row) for row in draws]
    return analysis


def _parse_draw_date(value: str, line_no: int, today: datetime.date) -> datetime.date:
    """Parse a strict zero-padded YYYY-MM-DD draw date that is not in the future."""
    if not value:
        raise SnapshotLoadError(f"Row {line_no} missing date")
    if not ISO_DATE_RE.fullmatch(value):
        raise SnapshotLoadError(
            f"Row {line_no} has invalid date format: {value!r} (expected YYYY-MM-DD)"
        )
    try:
        parsed = datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise SnapshotLoadError(f"Row {line_no} has invalid calendar date: {value}") from exc
    if parsed > today:
        raise SnapshotLoadError(f"Row {line_no} has future date: {value}")
    return parsed


def _parse_prize_cell(field: str, value: str, line_no: int) -> List[str]:
    """Split a prize cell into digit strings of the exact width, keeping leading zeros."""
    if not value:
        return []
    tokens = [token.strip() for token in value.split(",")]
    width = PRIZE_WIDTHS[field]
    for token in tokens:
        if not (token.isascii() and token.isdigit()):
            raise SnapshotLoadError(f"Row {line_no} has malformed prize value in '{field}'")
        if len(token) != width:
            raise SnapshotLoadError(
                f"Row {line_no} has invalid width in '{field}': "
                f"'{token}' has {len(token)} digits, expected {width}"
            )
    return tokens


def _validate_draw_completeness(
    draw_date: datetime.date,
    prizes: Dict[str, List[str]],
    line_no: int,
) -> None:
    """Require the full prize set for the draw's era and near1 adjacent to first."""
    expected_counts = (
        PRE_2015_PRIZE_COUNTS if draw_date < POST_2015_ERA_START else POST_2015_PRIZE_COUNTS
    )
    for field, expected in expected_counts.items():
        if len(prizes[field]) != expected:
            raise SnapshotLoadError(
                f"Row {line_no} has {len(prizes[field])} value(s) in '{field}', "
                f"expected {expected} for a draw on {draw_date.isoformat()}"
            )

    first = int(prizes["first"][0])
    expected_near1 = {f"{(first + step) % 1_000_000:06d}" for step in (-1, 1)}
    if set(prizes["near1"]) != expected_near1:
        raise SnapshotLoadError(
            f"Row {line_no} has near1 values that are not adjacent to the first prize"
        )


def _validate_and_parse_csv_bytes(
    raw_bytes: bytes,
    source_name: str,
    today: datetime.date,
) -> List[Tuple[datetime.date, Dict[str, str]]]:
    """Validate the raw dataset contract and return the chronologically ordered rows."""
    if not raw_bytes:
        raise SnapshotLoadError(f"CSV file is empty: {source_name}")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SnapshotLoadError(f"CSV file is not valid UTF-8: {exc}") from exc

    parsed_rows: List[Tuple[datetime.date, Dict[str, str]]] = []
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        fieldnames = reader.fieldnames
        if not fieldnames:
            raise SnapshotLoadError(f"CSV has no header: {source_name}")

        missing_columns = REQUIRED_COLUMNS - set(fieldnames)
        if missing_columns:
            raise SnapshotLoadError(
                f"CSV missing required columns: {', '.join(sorted(missing_columns))}"
            )
        if len(fieldnames) != len(REQUIRED_COLUMNS):
            raise SnapshotLoadError("CSV has duplicate or unexpected columns")

        for line_no, raw_row in enumerate(reader, start=2):
            if None in raw_row:
                raise SnapshotLoadError(f"Row {line_no} has extra unheaded columns")
            for key, value in raw_row.items():
                if value is None:
                    raise SnapshotLoadError(
                        f"Row {line_no} is missing value for column '{key}'"
                    )

            draw_date = _parse_draw_date(raw_row["date"].strip(), line_no, today)
            if parsed_rows:
                previous_date = parsed_rows[-1][0]
                if draw_date == previous_date:
                    raise SnapshotLoadError(f"Row {line_no} has duplicate date: {draw_date}")
                if draw_date < previous_date:
                    raise SnapshotLoadError(
                        f"Row {line_no} is out of chronological order: "
                        f"{draw_date} appears after {previous_date}"
                    )

            prizes = {
                field: _parse_prize_cell(field, raw_row[field].strip(), line_no)
                for field in PRIZE_FIELDS
            }
            _validate_draw_completeness(draw_date, prizes, line_no)

            row = {"date": draw_date.isoformat()}
            row.update((field, ",".join(tokens)) for field, tokens in prizes.items())
            parsed_rows.append((draw_date, row))
    except csv.Error as exc:
        raise SnapshotLoadError(f"Malformed CSV syntax: {exc}") from exc

    if not parsed_rows:
        raise SnapshotLoadError("CSV has no data rows")
    return parsed_rows


def _build_snapshot_from_bytes(
    raw_bytes: bytes,
    csv_path: Path,
    stat_result: os.stat_result,
    window_years: int,
    today: datetime.date,
    loaded_at: str,
) -> DatasetSnapshot:
    """Validate raw CSV bytes and build a single immutable snapshot with precomputed views."""
    source_name = csv_path.name
    parsed_rows = _validate_and_parse_csv_bytes(raw_bytes, source_name, today)

    all_draws = tuple(row for _, row in parsed_rows)
    start_date = parsed_rows[0][0]
    end_date = parsed_rows[-1][0]
    years_covered = end_date.year - start_date.year + 1

    try:
        cutoff_date = end_date - datetime.timedelta(days=365 * window_years)
    except OverflowError:
        cutoff_date = datetime.date.min
    sample_rows = [
        (draw_date, row)
        for draw_date, row in parsed_rows
        if draw_date >= cutoff_date
    ]
    sample_draws = tuple(row for _, row in sample_rows)
    sample_start_date = sample_rows[0][0]
    sample_end_date = sample_rows[-1][0]
    period_label = f"{window_years}-year ({sample_start_date.year}-{sample_end_date.year})"

    sample_analysis = _build_analysis_from_draws(sample_draws, str(csv_path))

    hot_cold_raw: Dict[str, Dict[str, Any]] = {}
    history_data: Dict[str, Dict[str, Any]] = {}
    for field in PRIZE_FIELDS:
        hot_cold = sample_analysis.get_hot_cold_numbers(field, top_n=20)
        hot_cold_raw[field] = hot_cold
        if hot_cold:
            history_data[field] = {
                "hot": [num for num, _count, _pct in hot_cold["hot_numbers"]],
                "cold": [num for num, _count, _pct in hot_cold["cold_numbers"]],
                "total_appearances": hot_cold["total_appearances"],
            }

    stats_prize_analysis: Dict[str, Dict[str, Any]] = {}
    for field in STATS_PRIZE_FIELDS:
        dist = sample_analysis.analyze_distribution(field, list(sample_draws))
        if "error" not in dist:
            stats_prize_analysis[field] = {
                "unique_numbers": dist["unique_numbers"],
                "total_appearances": dist["total_numbers"],
                "distribution_evenness": dist["distribution_evenness"],
                "most_common": {
                    "number": dist["most_common"][0][0],
                    "count": dist["most_common"][0][1],
                }
                if dist["most_common"]
                else None,
            }

    temporal = sample_analysis.analyze_temporal_patterns()
    holidays = sample_analysis.analyze_holiday_correlation()

    digest = hashlib.sha256(raw_bytes).hexdigest()
    return DatasetSnapshot(
        version=f"sha256:{digest[:16]}",
        sha256=digest,
        source=source_name,
        source_mtime=_source_mtime_iso(stat_result),
        source_size=stat_result.st_size,
        loaded_at=loaded_at,
        total_draws=len(all_draws),
        start_date=start_date,
        end_date=end_date,
        years_covered=years_covered,
        window_years=window_years,
        sample_start_date=sample_start_date,
        sample_end_date=sample_end_date,
        sample_draw_count=len(sample_draws),
        period_label=period_label,
        all_draws=all_draws,
        sample_draws=sample_draws,
        hot_cold_raw=hot_cold_raw,
        history_data=history_data,
        stats_prize_analysis=stats_prize_analysis,
        stats_temporal={"draws_by_season": temporal["draws_by_season"]},
        stats_holidays={
            "draws_on_holidays": holidays["holiday_draws"],
            "draws_on_cultural_dates": holidays["cultural_draws"],
            "regular_draws": holidays["regular_draws"],
        },
    )


class SnapshotManager:
    """Thread-safe manager for bounded TTL or pinned dataset snapshots."""

    def __init__(
        self,
        csv_path: Path,
        refresh_policy: str = DEFAULT_REFRESH_POLICY,
        refresh_interval_seconds: int = DEFAULT_REFRESH_INTERVAL_SECONDS,
        max_data_age_days: Optional[int] = None,
        window_years: int = DEFAULT_WINDOW_YEARS,
        today_provider: Callable[[], datetime.date] = datetime.date.today,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
    ):
        if refresh_policy not in VALID_REFRESH_POLICIES:
            raise ValueError(
                f"Invalid refresh_policy '{refresh_policy}'. "
                f"Expected one of: {', '.join(sorted(VALID_REFRESH_POLICIES))}"
            )
        if refresh_interval_seconds < 0 or refresh_interval_seconds > MAX_REFRESH_INTERVAL_SECONDS:
            raise ValueError(
                f"refresh_interval_seconds must be between 0 and {MAX_REFRESH_INTERVAL_SECONDS}"
            )
        if max_data_age_days is not None and max_data_age_days < 0:
            raise ValueError("max_data_age_days must be non-negative or None")
        if window_years < 1 or window_years > MAX_WINDOW_YEARS:
            raise ValueError(f"window_years must be between 1 and {MAX_WINDOW_YEARS}")

        self.csv_path = Path(csv_path)
        self.refresh_policy = refresh_policy
        self.refresh_interval_seconds = (
            0 if refresh_policy == "pinned" else int(refresh_interval_seconds)
        )
        self.max_data_age_days = max_data_age_days
        self.window_years = int(window_years)
        self.today_provider = today_provider
        self.monotonic_clock = monotonic_clock
        self.wall_clock = wall_clock

        # Held for a whole load, so liveness must never take it.
        self._load_lock = threading.Lock()
        self._record = _LoadRecord()

    def get_state(self, force_refresh: bool = False) -> SnapshotState:
        """Return a consistent SnapshotState, refreshing according to policy."""
        if force_refresh or self._is_load_due(self._record):
            with self._load_lock:
                # Another request may have finished the load while this one waited.
                if force_refresh or self._is_load_due(self._record):
                    self._attempt_load()
        return self._build_state(self._record)

    def peek_state(self) -> SnapshotState:
        """Return the last published state without reading the source or waiting."""
        return self._build_state(self._record)

    def _is_load_due(self, record: _LoadRecord) -> bool:
        return record.next_load_at is not None and self.monotonic_clock() >= record.next_load_at

    def _seconds_until_next_load(self, record: _LoadRecord) -> Optional[int]:
        """Return the wait after a completed load, or None to never re-read.

        A failed load is retried after a short bounded wait instead of the full TTL.
        A pinned manager retries only until it has loaded its first snapshot.
        """
        if self.refresh_policy == "pinned":
            return FAILED_LOAD_RETRY_SECONDS if record.snapshot is None else None
        if record.reload_error is not None:
            return min(FAILED_LOAD_RETRY_SECONDS, self.refresh_interval_seconds)
        return self.refresh_interval_seconds

    def _attempt_load(self) -> None:
        """Load/refresh the snapshot, recording any failure and keeping last-known-good."""
        previous = self._record
        checked_at = _utc_now_iso(self.wall_clock)
        kind: Optional[str] = None
        message: Optional[str] = None
        snapshot = previous.snapshot

        try:
            snapshot = self._load_candidate(previous.snapshot, checked_at)
        except FileNotFoundError:
            kind, message = "missing", f"CSV file not found: {self.csv_path.name}"
        except OSError as exc:
            kind = "unreadable"
            message = f"Failed to read CSV: {exc.strerror or type(exc).__name__}"
        except SnapshotLoadError as exc:
            kind, message = "malformed", str(exc)
        except Exception as exc:
            # Fail closed: an unforeseen error must not leave the old snapshot "ready".
            kind = "internal"
            message = f"Unexpected {type(exc).__name__} while loading {self.csv_path.name}"

        record = _LoadRecord(
            snapshot=snapshot,
            last_checked_at=checked_at,
            reload_error=message,
            reload_error_kind=kind,
            last_reload_failed_at=(
                previous.last_reload_failed_at
                if kind is None
                else _utc_now_iso(self.wall_clock)
            ),
        )
        # Count the wait from the end of the load, so slow reads cannot run back to back.
        wait_seconds = self._seconds_until_next_load(record)
        self._record = replace(
            record,
            next_load_at=(
                None if wait_seconds is None else self.monotonic_clock() + wait_seconds
            ),
        )

    def _load_candidate(
        self,
        current: Optional[DatasetSnapshot],
        checked_at: str,
    ) -> DatasetSnapshot:
        """Read and validate the source, reusing the current snapshot for identical bytes."""
        # Checked before opening, because opening a FIFO would block.
        if self.csv_path.exists() and not self.csv_path.is_file():
            raise SnapshotLoadError(f"CSV path is not a regular file: {self.csv_path.name}")

        # Stat the open file, not the path, which may be replaced at any time.
        with open(self.csv_path, "rb") as handle:
            stat_result = os.fstat(handle.fileno())
            if not stat.S_ISREG(stat_result.st_mode):
                raise SnapshotLoadError(f"CSV path is not a regular file: {self.csv_path.name}")
            raw_bytes = handle.read()

        if current is not None and current.sha256 == hashlib.sha256(raw_bytes).hexdigest():
            return replace(current, source_mtime=_source_mtime_iso(stat_result))

        return _build_snapshot_from_bytes(
            raw_bytes=raw_bytes,
            csv_path=self.csv_path,
            stat_result=stat_result,
            window_years=self.window_years,
            today=self.today_provider(),
            loaded_at=checked_at,
        )

    def _cache_seconds(
        self,
        record: _LoadRecord,
        snapshot: DatasetSnapshot,
        age_days: int,
    ) -> int:
        """Return how long a ready response stays current: until the next refresh or age limit."""
        if record.next_load_at is None:
            return 0
        seconds = record.next_load_at - self.monotonic_clock()
        # The refresh interval is at most a day, so only the last ready day can end sooner.
        if self.max_data_age_days is not None and age_days >= self.max_data_age_days:
            stale_from = datetime.datetime.combine(
                snapshot.end_date + datetime.timedelta(days=self.max_data_age_days + 1),
                datetime.time.min,
            )
            # Ages use the local calendar date, so the limit falls on local midnight.
            seconds = min(seconds, stale_from.timestamp() - self.wall_clock().timestamp())
        return max(0, int(seconds))

    def _build_state(self, record: _LoadRecord) -> SnapshotState:
        """Describe one published record, evaluating data age against today's date."""
        snapshot = record.snapshot
        age_days: Optional[int] = None
        reason: Optional[str] = None
        cache_seconds = 0

        if snapshot is None:
            status = "unavailable"
            reason = record.reload_error or "Dataset snapshot has not been loaded"
        else:
            age_days = (self.today_provider() - snapshot.end_date).days
            if record.reload_error is not None:
                status = DEGRADED_STATUS_BY_ERROR_KIND[record.reload_error_kind]
                reason = (
                    f"Serving last-known-good snapshot {snapshot.version}; "
                    f"refresh failed: {record.reload_error}"
                )
            elif self.max_data_age_days is not None and age_days > self.max_data_age_days:
                status = "stale"
                reason = (
                    f"Latest draw {snapshot.end_date.isoformat()} is {age_days} days old "
                    f"(max allowed: {self.max_data_age_days})"
                )
            else:
                status = "ready"
                cache_seconds = self._cache_seconds(record, snapshot, age_days)

        return SnapshotState(
            snapshot=snapshot,
            refresh_policy=self.refresh_policy,
            refresh_interval_seconds=self.refresh_interval_seconds,
            max_data_age_days=self.max_data_age_days,
            last_checked_at=record.last_checked_at,
            reload_error=record.reload_error,
            last_reload_failed_at=record.last_reload_failed_at,
            data_status=status,
            ready=status == "ready",
            stale=status != "ready",
            degraded=snapshot is not None and record.reload_error is not None,
            reason=reason,
            latest_draw_age_days=age_days,
            refresh_due=self._is_load_due(record),
            cache_seconds=cache_seconds,
        )


def _build_generator_for_snapshot(snapshot: Optional[DatasetSnapshot]) -> LotteryGenerator:
    """Create a LotteryGenerator backed by the active snapshot without reading disk."""
    generator = LotteryGenerator.__new__(LotteryGenerator)
    if snapshot is not None:
        generator.analysis = _build_analysis_from_draws(snapshot.sample_draws, snapshot.source)
        generator.hot_cold_data = {
            field: dict(value) for field, value in snapshot.hot_cold_raw.items()
        }
    else:
        generator.analysis = None
        generator.hot_cold_data = {}
    return generator


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    """Multi-threaded stdlib WSGI server."""

    daemon_threads = True
    allow_reuse_address = True


class QuietWSGIRequestHandler(WSGIRequestHandler):
    """WSGI request handler that suppresses per-request stderr logs."""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class LotteryAPIApp:
    """PEP 3333 WSGI application for the Thai Lottery reporting and generator API."""

    def __init__(
        self,
        snapshot_manager: SnapshotManager,
        today_provider: Callable[[], datetime.date] = datetime.date.today,
    ):
        self.snapshot_manager = snapshot_manager
        self.today_provider = today_provider

    def warmup(self) -> SnapshotState:
        """Load initial snapshot eagerly (without raising on missing/malformed files)."""
        return self.snapshot_manager.get_state()

    def get_analysis(self) -> LotteryDataAnalysis:
        """Return a LotteryDataAnalysis view over the current snapshot's full draws."""
        state = self.snapshot_manager.get_state()
        if state.snapshot is None:
            raise SnapshotLoadError(state.reason or "Dataset snapshot unavailable")
        return _build_analysis_from_draws(state.snapshot.all_draws, state.snapshot.source)

    def handle_request(
        self,
        method: str,
        path: str,
        query_string: str = "",
    ) -> Tuple[int, Dict[str, str], Optional[Dict[str, Any]]]:
        """Dispatch an HTTP request and return (status_code, headers, json_payload_or_None)."""
        method_upper = method.upper()
        base_headers: Dict[str, str] = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        }

        if method_upper == "OPTIONS":
            return 204, base_headers, None

        if method_upper != "GET":
            return (
                405,
                {**base_headers, "Allow": "GET, OPTIONS", "Cache-Control": "no-store"},
                {
                    "error": "Method not allowed",
                    "message": "Only GET and OPTIONS requests are supported",
                },
            )

        query_params = parse_qs(query_string, keep_blank_values=True)

        if path in ("/health", "/health/live"):
            return self._handle_health(base_headers)
        if path in ("/ready", "/health/ready"):
            return self._handle_ready(base_headers)
        if path == "/api/info":
            return self._handle_info(base_headers)
        if path == "/api/history":
            return self._handle_history(base_headers)
        if path == "/api/stats":
            return self._handle_stats(base_headers)
        if path == "/api/today":
            return self._handle_today(base_headers)
        if path == "/api/generate":
            return self._handle_generate(base_headers, query_params)

        return (
            404,
            {**base_headers, "Cache-Control": "no-store"},
            {
                "error": "Endpoint not found",
                "message": AVAILABLE_ENDPOINTS_MESSAGE,
            },
        )

    def _headers_with_snapshot(
        self,
        base_headers: Dict[str, str],
        state: SnapshotState,
        cacheable: bool = False,
    ) -> Dict[str, str]:
        headers = dict(base_headers)
        if state.snapshot is not None:
            headers["X-Snapshot-Version"] = state.snapshot.version
        if cacheable and state.cache_seconds > 0:
            headers["Cache-Control"] = f"public, max-age={state.cache_seconds}"
        else:
            headers["Cache-Control"] = "no-store"
        return headers

    def _unavailable_response(
        self,
        base_headers: Dict[str, str],
        state: SnapshotState,
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        return (
            503,
            self._headers_with_snapshot(base_headers, state, cacheable=False),
            {
                "error": "Dataset snapshot unavailable",
                "message": state.reason or "Dataset snapshot is not loaded",
                "ready": False,
                "data_status": state.data_status,
                "snapshot": None,
            },
        )

    def _handle_health(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        # Liveness reports the last published state; it must not read data or wait for a load.
        state = self.snapshot_manager.peek_state()
        return (
            200,
            self._headers_with_snapshot(base_headers, state, cacheable=False),
            {
                "status": "ok",
                "message": "Thai Lottery API running",
                "live": True,
                "ready": state.ready,
                "data_status": state.data_status,
                "reason": state.reason,
                "refresh_due": state.refresh_due,
                "snapshot": state.to_metadata(),
            },
        )

    def _handle_ready(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        state = self.snapshot_manager.get_state()
        status_code = 200 if state.ready else 503
        return (
            status_code,
            self._headers_with_snapshot(base_headers, state, cacheable=False),
            {
                "status": "ready" if state.ready else "not_ready",
                "live": True,
                "ready": state.ready,
                "data_status": state.data_status,
                "reason": state.reason,
                "snapshot": state.to_metadata(),
            },
        )

    def _handle_info(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        state = self.snapshot_manager.get_state()
        if state.snapshot is None:
            return self._unavailable_response(base_headers, state)

        snap = state.snapshot
        metadata = state.to_metadata()
        return (
            200,
            self._headers_with_snapshot(base_headers, state, cacheable=True),
            {
                "generator": {
                    "modes": {
                        "pure_random": {
                            "name": "Pure Random",
                            "description": "Cryptographically secure, completely random",
                        },
                        "data_driven": {
                            "name": "Data-Driven",
                            "description": "Weighted by 3+ years of historical patterns",
                        },
                        "thai_aware": {
                            "name": "Thai-Aware",
                            "description": "Considers Thai holidays and cultural luck",
                        },
                    }
                },
                "data": {
                    "total_draws": snap.total_draws,
                    "start_date": snap.start_date.isoformat(),
                    "end_date": snap.end_date.isoformat(),
                    "years_covered": snap.years_covered,
                },
                "sample": metadata["sample"],
                "snapshot": metadata,
            },
        )

    def _handle_history(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        state = self.snapshot_manager.get_state()
        if state.snapshot is None:
            return self._unavailable_response(base_headers, state)

        snap = state.snapshot
        return (
            200,
            self._headers_with_snapshot(base_headers, state, cacheable=True),
            {
                "status": "success",
                "data": snap.history_data,
                "period": snap.period_label,
                "cache_seconds": state.cache_seconds,
                "snapshot": state.to_metadata(),
            },
        )

    def _handle_stats(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        state = self.snapshot_manager.get_state()
        if state.snapshot is None:
            return self._unavailable_response(base_headers, state)

        snap = state.snapshot
        return (
            200,
            self._headers_with_snapshot(base_headers, state, cacheable=True),
            {
                "status": "success",
                "prize_analysis": snap.stats_prize_analysis,
                "temporal": snap.stats_temporal,
                "holidays": snap.stats_holidays,
                "period": snap.period_label,
                "snapshot": state.to_metadata(),
            },
        )

    def _handle_today(
        self,
        base_headers: Dict[str, str],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        today = self.today_provider()
        context = get_event_context(today)
        is_auspicious = is_holiday(today)
        return (
            200,
            {**base_headers, "Cache-Control": "no-store"},
            {
                "date": today.isoformat(),
                "context": context,
                "is_auspicious": is_auspicious,
                "day_name": today.strftime("%A"),
            },
        )

    def _handle_generate(
        self,
        base_headers: Dict[str, str],
        query_params: Dict[str, List[str]],
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        mode_values = query_params.get("mode")
        raw_mode = mode_values[0] if mode_values else "pure"
        mode = raw_mode.strip().lower() if raw_mode.strip() else "pure"

        if mode not in ("pure", "driven", "thai"):
            return (
                400,
                {**base_headers, "Cache-Control": "no-store"},
                {"error": "Invalid mode"},
            )

        state = self.snapshot_manager.get_state()
        if mode in ("driven", "thai") and state.snapshot is None:
            return self._unavailable_response(base_headers, state)

        gen = _build_generator_for_snapshot(state.snapshot)
        if mode == "driven":
            numbers = gen.generate_data_driven()
        elif mode == "thai":
            numbers = gen.generate_thai_aware()
        else:
            numbers = gen.generate_pure_random()

        return (
            200,
            self._headers_with_snapshot(base_headers, state, cacheable=False),
            {
                "status": "success",
                "mode": mode,
                "numbers": numbers,
                "snapshot": state.to_metadata(),
            },
        )

    def __call__(
        self,
        environ: Dict[str, Any],
        start_response: Callable[[str, List[Tuple[str, str]]], Any],
    ) -> List[bytes]:
        """PEP 3333 WSGI entry point."""
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        query_string = environ.get("QUERY_STRING", "")

        try:
            status_code, headers, payload = self.handle_request(method, path, query_string)
        except Exception as exc:  # pragma: no cover - defensive 500 boundary
            status_code = 500
            headers = {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
                "Cache-Control": "no-store",
            }
            payload = {
                "error": "Internal server error",
                "message": str(exc),
            }

        reason_phrase = HTTPStatus(status_code).phrase
        status_line = f"{status_code} {reason_phrase}"

        if payload is None:
            body = b""
            response_headers = list(headers.items())
        else:
            body = json.dumps(payload).encode("utf-8")
            response_headers = [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
                *headers.items(),
            ]

        start_response(status_line, response_headers)
        return [body]

    def make_server(
        self,
        host: str = "0.0.0.0",
        port: int = 5000,
        quiet: bool = False,
    ) -> ThreadingWSGIServer:
        """Create a threaded stdlib WSGI server bound to (host, port)."""
        handler = QuietWSGIRequestHandler if quiet else WSGIRequestHandler
        return make_server(
            host,
            port,
            self,
            server_class=ThreadingWSGIServer,
            handler_class=handler,
        )

    def run(
        self,
        host: str = "0.0.0.0",
        port: int = 5000,
        debug: bool = False,  # noqa: ARG002 - kept for compatibility
        quiet: bool = False,
    ) -> None:
        """Run the built-in WSGI HTTP server, loading the first snapshot in the background."""
        server = self.make_server(host=host, port=port, quiet=quiet)
        bound_host, bound_port = server.server_address[:2]
        if not quiet:
            print(f"Thai Lottery API listening on http://{bound_host}:{bound_port}", flush=True)

        def load_first_snapshot() -> None:
            state = self.warmup()
            if not quiet:
                status_note = (
                    f"ready ({state.snapshot.version})"
                    if state.ready and state.snapshot
                    else f"not ready ({state.data_status}: {state.reason})"
                )
                print(
                    f"Thai Lottery API data [policy={state.refresh_policy}, status={status_note}]",
                    flush=True,
                )

        # A slow first read must not keep the liveness endpoint from answering.
        threading.Thread(target=load_first_snapshot, daemon=True).start()
        try:
            server.serve_forever()
        finally:
            server.server_close()


def _parse_int_env(name: str, default: Optional[int]) -> Optional[int]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _resolve_default_csv_path() -> Path:
    env_path = os.environ.get("LOTTERY_API_CSV_PATH")
    if env_path:
        return Path(env_path)
    cwd_candidate = Path(DEFAULT_CSV_FILENAME)
    if cwd_candidate.exists():
        return cwd_candidate
    return Path(__file__).resolve().parent / DEFAULT_CSV_FILENAME


def create_app(
    csv_path: Optional[str | Path] = None,
    refresh_policy: Optional[str] = None,
    refresh_interval_seconds: Optional[int] = None,
    max_data_age_days: Optional[int] = None,
    window_years: Optional[int] = None,
    today_provider: Callable[[], datetime.date] = datetime.date.today,
    monotonic_clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
    eager_load: bool = False,
) -> LotteryAPIApp:
    """Factory to construct a configured LotteryAPIApp instance."""
    resolved_csv = Path(csv_path) if csv_path is not None else _resolve_default_csv_path()
    resolved_policy = (
        refresh_policy
        if refresh_policy is not None
        else os.environ.get("LOTTERY_API_REFRESH_POLICY", DEFAULT_REFRESH_POLICY).strip().lower()
    )
    resolved_interval = (
        refresh_interval_seconds
        if refresh_interval_seconds is not None
        else _parse_int_env("LOTTERY_API_REFRESH_INTERVAL_SECONDS", DEFAULT_REFRESH_INTERVAL_SECONDS)
    )
    resolved_max_age = (
        max_data_age_days
        if max_data_age_days is not None
        else _parse_int_env("LOTTERY_API_MAX_DATA_AGE_DAYS", None)
    )
    resolved_window_years = (
        window_years
        if window_years is not None
        else _parse_int_env("LOTTERY_API_WINDOW_YEARS", DEFAULT_WINDOW_YEARS)
    )

    manager = SnapshotManager(
        csv_path=resolved_csv,
        refresh_policy=resolved_policy,
        refresh_interval_seconds=int(resolved_interval),
        max_data_age_days=resolved_max_age,
        window_years=int(resolved_window_years),
        today_provider=today_provider,
        monotonic_clock=monotonic_clock,
        wall_clock=wall_clock,
    )
    application = LotteryAPIApp(snapshot_manager=manager, today_provider=today_provider)
    if eager_load:
        application.warmup()
    return application


# Default WSGI application (lazy load on first request or warmup() so import never fails)
app = create_app(eager_load=False)


def get_analysis() -> LotteryDataAnalysis:
    """Return the active snapshot's LotteryDataAnalysis instance."""
    return app.get_analysis()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", 5000))
    app.run(
        host=host,
        port=port,
        debug=os.environ.get("FLASK_ENV") == "development",
    )
