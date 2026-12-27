"""
Synthetic-fixture tests for the optional reporting and generator API server.

Verifies:
- Stdlib-only import and local WSGI/HTTP startup (no Flask required)
- Liveness (/health) vs data readiness (/ready) separation
- Backward-compatible response keys plus additive snapshot metadata
- Snapshot and sample-window consistency across all endpoints
- Bounded TTL refresh, malformed/missing replacement fallback, and recovery
- Explicitly pinned snapshot policy
- Data-age staleness threshold handling
- Fail-closed readiness and prompt retry after failed loads
- Liveness that never waits for a dataset read
- Cache hints bounded by the next refresh and the data-age limit
- Dataset contract parity with validators.validate_csv_integrity (issue #19)
"""

from __future__ import annotations

import csv
import datetime
from io import BytesIO
import json
import os
from pathlib import Path
import random
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import api_server
import validators


FIELDNAMES = [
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


def _make_row(date: str, first: str, last2: str = "12", **overrides: str) -> dict[str, str]:
    """Build a complete synthetic draw for the era the date belongs to."""

    def numbers(start: int, count: int) -> str:
        return ",".join(str(start + offset) for offset in range(count))

    pre_reform = date < "2015-09-01"
    first_number = int(first)
    row = {
        "date": date,
        "first": first,
        "second": numbers(200001, 5),
        "third": numbers(300001, 10),
        "fourth": numbers(400001, 50),
        "fifth": numbers(500001, 100),
        "last2": last2,
        "last3f": "" if pre_reform else "123,012",
        "last3b": "456,457,458,459" if pre_reform else "456,045",
        "near1": ",".join(
            f"{(first_number + step) % 1_000_000:06d}" for step in (-1, 1)
        ),
    }
    row.update(overrides)
    return row


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def _wsgi_call(
    app: api_server.LotteryAPIApp,
    method: str,
    path: str,
    query_string: str = "",
) -> tuple[int, dict[str, str], dict | None]:
    captured: dict[str, object] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "wsgi.input": BytesIO(b""),
        "wsgi.errors": BytesIO(),
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.multithread": True,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    body = b"".join(app(environ, start_response))
    payload = json.loads(body.decode("utf-8")) if body else None
    return int(captured["status"]), dict(captured["headers"]), payload


class ApiServerSyntheticFixtureTests(unittest.TestCase):
    """End-to-end API behavior tests using isolated synthetic CSV fixtures."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.tmp_path = Path(self.temp_dir.name)
        self.today = datetime.date(2025, 5, 1)
        self.monotonic_now = [1000.0]
        self.wall_now = [datetime.datetime(2025, 5, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)]

    def _today(self) -> datetime.date:
        return self.today

    def _mono(self) -> float:
        return self.monotonic_now[0]

    def _wall(self) -> datetime.datetime:
        return self.wall_now[0]

    def _build_mixed_window_fixture(self, csv_path: Path) -> None:
        # Spans 2015 (outside the 3-year window) and 2024-2025 (inside).
        rows = [
            _make_row("2015-01-16", "999999", last2="99"),
            _make_row("2015-02-01", "999999", last2="99"),
            _make_row("2015-02-16", "999999", last2="99"),
            _make_row("2024-04-16", "111111", last2="11"),
            _make_row("2024-12-25", "222222", last2="22"),  # Cultural date
            _make_row("2025-04-13", "111111", last2="11"),  # Songkran holiday
        ]
        _write_csv(csv_path, rows)

    def test_module_import_and_live_http_server_startup(self) -> None:
        csv_path = self.tmp_path / "synthetic.csv"
        self._build_mixed_window_fixture(csv_path)

        app = api_server.create_app(
            csv_path=csv_path,
            refresh_policy="ttl",
            refresh_interval_seconds=120,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
            eager_load=True,
        )
        server = app.make_server(host="127.0.0.1", port=0, quiet=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))

        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"

        with urlopen(f"{base}/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
            self.assertTrue(resp.headers.get("X-Snapshot-Version", "").startswith("sha256:"))
            health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["message"], "Thai Lottery API running")
            self.assertTrue(health["live"])
            self.assertTrue(health["ready"])

        with urlopen(f"{base}/ready", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            ready = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ready["status"], "ready")
            self.assertTrue(ready["ready"])

        # CORS preflight OPTIONS
        options_req = Request(f"{base}/api/history", method="OPTIONS")
        with urlopen(options_req, timeout=5) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

        # 404 unknown route
        with self.assertRaises(HTTPError) as ctx_404:
            urlopen(f"{base}/api/does-not-exist", timeout=5)
        try:
            self.assertEqual(ctx_404.exception.code, 404)
            body_404 = json.loads(ctx_404.exception.read().decode("utf-8"))
            self.assertEqual(body_404["error"], "Endpoint not found")
            self.assertIn("/ready", body_404["message"])
        finally:
            ctx_404.exception.close()

        # 405 unsupported method
        post_req = Request(f"{base}/api/info", method="POST", data=b"")
        with self.assertRaises(HTTPError) as ctx_405:
            urlopen(post_req, timeout=5)
        try:
            self.assertEqual(ctx_405.exception.code, 405)
        finally:
            ctx_405.exception.close()

    def test_all_endpoints_share_exact_same_snapshot_and_sample_window(self) -> None:
        csv_path = self.tmp_path / "synthetic.csv"
        self._build_mixed_window_fixture(csv_path)

        app = api_server.create_app(
            csv_path=csv_path,
            refresh_policy="ttl",
            refresh_interval_seconds=600,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
        )

        status_info, headers_info, info = _wsgi_call(app, "GET", "/api/info")
        status_hist, headers_hist, history = _wsgi_call(app, "GET", "/api/history")
        status_stats, headers_stats, stats = _wsgi_call(app, "GET", "/api/stats")
        status_gen, headers_gen, generated = _wsgi_call(app, "GET", "/api/generate", "mode=driven")

        self.assertEqual((status_info, status_hist, status_stats, status_gen), (200, 200, 200, 200))

        # All endpoints expose identical snapshot version and SHA-256
        versions = {
            info["snapshot"]["version"],
            history["snapshot"]["version"],
            stats["snapshot"]["version"],
            generated["snapshot"]["version"],
            headers_info["X-Snapshot-Version"],
            headers_hist["X-Snapshot-Version"],
            headers_stats["X-Snapshot-Version"],
            headers_gen["X-Snapshot-Version"],
        }
        self.assertEqual(len(versions), 1)

        # /api/info preserves full dataset overview keys AND reports sample window
        self.assertEqual(info["data"]["total_draws"], 6)
        self.assertEqual(info["data"]["start_date"], "2015-01-16")
        self.assertEqual(info["data"]["end_date"], "2025-04-13")
        self.assertEqual(info["data"]["years_covered"], 11)
        self.assertEqual(info["sample"]["draw_count"], 3)
        self.assertEqual(info["sample"]["start_date"], "2024-04-16")
        self.assertEqual(info["sample"]["end_date"], "2025-04-13")
        self.assertEqual(info["sample"]["period"], "3-year (2024-2025)")
        self.assertIn("pure_random", info["generator"]["modes"])
        self.assertIn("data_driven", info["generator"]["modes"])
        self.assertIn("thai_aware", info["generator"]["modes"])

        # /api/history uses the 3-year sample (NOT 2015 draws!) and dynamic period
        self.assertEqual(history["status"], "success")
        self.assertEqual(history["period"], "3-year (2024-2025)")
        self.assertEqual(history["cache_seconds"], 600)
        self.assertEqual(history["data"]["first"]["total_appearances"], 3)
        self.assertEqual(history["data"]["first"]["hot"][0], "111111")
        self.assertNotIn("999999", history["data"]["first"]["hot"])

        # /api/stats uses the EXACT same 3-year sample across prize_analysis, temporal, and holidays
        self.assertEqual(stats["status"], "success")
        self.assertEqual(stats["period"], "3-year (2024-2025)")
        self.assertEqual(stats["prize_analysis"]["first"]["total_appearances"], 3)
        self.assertEqual(stats["prize_analysis"]["first"]["most_common"], {"number": "111111", "count": 2})
        self.assertEqual(sum(stats["temporal"]["draws_by_season"].values()), 3)
        holiday_sum = (
            stats["holidays"]["draws_on_holidays"]
            + stats["holidays"]["draws_on_cultural_dates"]
            + stats["holidays"]["regular_draws"]
        )
        self.assertEqual(holiday_sum, 3)
        self.assertEqual(stats["holidays"]["draws_on_holidays"], 1)  # 2025-04-13 Songkran
        self.assertEqual(stats["holidays"]["draws_on_cultural_dates"], 1)  # 2024-12-25 Christmas
        self.assertEqual(stats["holidays"]["regular_draws"], 1)  # 2024-04-16

        # /api/generate driven mode pulls hot numbers from the 3-year sample, not 2015
        self.assertEqual(generated["status"], "success")
        self.assertEqual(generated["mode"], "driven")
        self.assertEqual(set(generated["numbers"].keys()), set(api_server.PRIZE_FIELDS))

        with mock.patch.object(random, "random", return_value=0.0):
            with mock.patch.object(random, "choice", side_effect=lambda seq: seq[0]):
                status_det, _, det_gen = _wsgi_call(app, "GET", "/api/generate", "mode=driven")
        self.assertEqual(status_det, 200)
        self.assertEqual(det_gen["numbers"]["first"], "111111")
        self.assertNotEqual(det_gen["numbers"]["first"], "999999")

    def test_generate_modes_and_today_endpoint(self) -> None:
        csv_path = self.tmp_path / "synthetic.csv"
        self._build_mixed_window_fixture(csv_path)

        holiday_date = datetime.date(2025, 4, 13)
        app = api_server.create_app(
            csv_path=csv_path,
            today_provider=lambda: holiday_date,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
        )

        status_today, _, today_body = _wsgi_call(app, "GET", "/api/today")
        self.assertEqual(status_today, 200)
        self.assertEqual(today_body["date"], "2025-04-13")
        self.assertTrue(today_body["is_auspicious"])
        self.assertIn("Songkran", today_body["context"])
        self.assertEqual(today_body["day_name"], "Sunday")

        for mode in ("pure", "driven", "thai"):
            status, _, body = _wsgi_call(app, "GET", "/api/generate", f"mode={mode}")
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "success")
            self.assertEqual(body["mode"], mode)
            self.assertEqual(len(body["numbers"]["first"]), 6)

        # Default mode when omitted is pure
        status_default, _, body_default = _wsgi_call(app, "GET", "/api/generate")
        self.assertEqual(status_default, 200)
        self.assertEqual(body_default["mode"], "pure")

        # Invalid mode returns 400
        status_bad, _, body_bad = _wsgi_call(app, "GET", "/api/generate", "mode=invalid")
        self.assertEqual(status_bad, 400)
        self.assertEqual(body_bad, {"error": "Invalid mode"})

    def test_liveness_vs_readiness_when_initial_csv_missing(self) -> None:
        missing_path = self.tmp_path / "missing.csv"
        app = api_server.create_app(
            csv_path=missing_path,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
        )

        # Liveness stays 200 with existing keys intact, while reporting ready=False
        status_h, _, health = _wsgi_call(app, "GET", "/health")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["message"], "Thai Lottery API running")
        self.assertTrue(health["live"])
        self.assertFalse(health["ready"])
        self.assertEqual(health["data_status"], "unavailable")
        self.assertIsNone(health["snapshot"])

        # Readiness returns 503 on both /ready and /health/ready
        for ready_path in ("/ready", "/health/ready"):
            status_r, _, ready = _wsgi_call(app, "GET", ready_path)
            self.assertEqual(status_r, 503)
            self.assertEqual(ready["status"], "not_ready")
            self.assertTrue(ready["live"])
            self.assertFalse(ready["ready"])
            self.assertEqual(ready["data_status"], "unavailable")
            self.assertIn("not found", ready["reason"].lower())

        # Data-dependent endpoints return 503
        for endpoint, qs in (
            ("/api/info", ""),
            ("/api/history", ""),
            ("/api/stats", ""),
            ("/api/generate", "mode=driven"),
            ("/api/generate", "mode=thai"),
        ):
            status, _, body = _wsgi_call(app, "GET", endpoint, qs)
            self.assertEqual(status, 503, f"Expected 503 for {endpoint}?{qs}")
            self.assertFalse(body["ready"])
            self.assertEqual(body["data_status"], "unavailable")

        # Pure random and /api/today do not require CSV snapshot
        status_pure, _, pure_body = _wsgi_call(app, "GET", "/api/generate", "mode=pure")
        self.assertEqual(status_pure, 200)
        self.assertIsNone(pure_body["snapshot"])

        status_today, _, _ = _wsgi_call(app, "GET", "/api/today")
        self.assertEqual(status_today, 200)

    def test_malformed_initial_csv_variants_fail_readiness_cleanly(self) -> None:
        malformed_cases = {
            "empty.csv": "",
            "missing_columns.csv": "date,first\n2025-01-16,123456\n",
            "no_rows.csv": ",".join(FIELDNAMES) + "\n",
            "bad_date.csv": ",".join(FIELDNAMES) + "\n16-01-2025,123456,,,,,,,,\n",
            "duplicate_date.csv": (
                ",".join(FIELDNAMES)
                + "\n2025-01-16,123456,,,,,,,,\n2025-01-16,654321,,,,,,,,\n"
            ),
            "future_date.csv": ",".join(FIELDNAMES) + "\n2025-06-01,123456,,,,,,,,\n",
            "bad_prize.csv": ",".join(FIELDNAMES) + "\n2025-01-16,12AB56,,,,,,,,\n",
            "truncated_row.csv": ",".join(FIELDNAMES) + "\n2025-01-16,123456\n",
            "no_prize_values.csv": ",".join(FIELDNAMES) + "\n2025-01-16,,,,,,,,,\n",
        }

        for filename, content in malformed_cases.items():
            with self.subTest(case=filename):
                path = self.tmp_path / filename
                path.write_text(content, encoding="utf-8")
                app = api_server.create_app(
                    csv_path=path,
                    today_provider=self._today,
                    monotonic_clock=self._mono,
                    wall_clock=self._wall,
                )
                status_h, _, health = _wsgi_call(app, "GET", "/health")
                status_r, _, ready = _wsgi_call(app, "GET", "/ready")
                self.assertEqual(status_h, 200)
                self.assertFalse(health["ready"])
                self.assertEqual(status_r, 503)
                self.assertEqual(ready["data_status"], "unavailable")
                self.assertTrue(ready["reason"])

    def test_ttl_refresh_valid_replacement_malformed_replacement_and_recovery(self) -> None:
        csv_path = self.tmp_path / "live.csv"
        _write_csv(
            csv_path,
            [
                _make_row("2025-01-16", "111111", last2="11"),
                _make_row("2025-02-01", "111111", last2="11"),
            ],
        )

        app = api_server.create_app(
            csv_path=csv_path,
            refresh_policy="ttl",
            refresh_interval_seconds=60,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
        )

        status_r1, _, r1 = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r1, 200)
        v1 = r1["snapshot"]["version"]
        self.assertEqual(r1["snapshot"]["end_date"], "2025-02-01")
        self.assertEqual(r1["snapshot"]["total_draws"], 2)

        # Replace on disk with valid v2 BEFORE TTL expires -> bounded policy keeps v1
        _write_csv(
            csv_path,
            [
                _make_row("2025-01-16", "111111", last2="11"),
                _make_row("2025-02-01", "111111", last2="11"),
                _make_row("2025-03-01", "333333", last2="33"),
            ],
        )
        self.monotonic_now[0] += 30.0
        status_before, _, info_before = _wsgi_call(app, "GET", "/api/info")
        self.assertEqual(status_before, 200)
        self.assertEqual(info_before["snapshot"]["version"], v1)
        self.assertEqual(info_before["data"]["total_draws"], 2)

        # Advance past TTL -> atomically picks up v2 across all endpoints
        self.monotonic_now[0] += 31.0
        self.wall_now[0] += datetime.timedelta(seconds=61)
        status_r2, _, r2 = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r2, 200)
        v2 = r2["snapshot"]["version"]
        self.assertNotEqual(v2, v1)
        self.assertEqual(r2["snapshot"]["end_date"], "2025-03-01")
        self.assertEqual(r2["snapshot"]["total_draws"], 3)

        _, _, hist_v2 = _wsgi_call(app, "GET", "/api/history")
        _, _, stats_v2 = _wsgi_call(app, "GET", "/api/stats")
        self.assertEqual(hist_v2["snapshot"]["version"], v2)
        self.assertEqual(stats_v2["snapshot"]["version"], v2)
        self.assertEqual(hist_v2["data"]["first"]["total_appearances"], 3)
        self.assertEqual(stats_v2["prize_analysis"]["first"]["total_appearances"], 3)

        # Replace with malformed CSV and advance past TTL -> preserves last-known-good v2
        # while marking readiness 503 and flagging stale/degraded metadata
        csv_path.write_text("corrupt,header\nnot-a-date,bad\n", encoding="utf-8")
        self.monotonic_now[0] += 61.0
        self.wall_now[0] += datetime.timedelta(seconds=61)

        status_r_bad, _, r_bad = _wsgi_call(app, "GET", "/ready")
        status_h_bad, _, h_bad = _wsgi_call(app, "GET", "/health")
        status_info_bad, headers_info_bad, info_bad = _wsgi_call(app, "GET", "/api/info")
        status_hist_bad, _, hist_bad = _wsgi_call(app, "GET", "/api/history")

        self.assertEqual(status_h_bad, 200)
        self.assertTrue(h_bad["live"])
        self.assertFalse(h_bad["ready"])
        self.assertEqual(h_bad["data_status"], "degraded_malformed_replacement")

        self.assertEqual(status_r_bad, 503)
        self.assertFalse(r_bad["ready"])
        self.assertEqual(r_bad["data_status"], "degraded_malformed_replacement")
        self.assertEqual(r_bad["snapshot"]["version"], v2)
        self.assertTrue(r_bad["snapshot"]["stale"])
        self.assertTrue(r_bad["snapshot"]["degraded"])
        self.assertIn("missing required columns", r_bad["snapshot"]["reload_error"].lower())

        # Data endpoints still serve last-known-good v2 with explicit stale/degraded metadata
        self.assertEqual(status_info_bad, 200)
        self.assertEqual(headers_info_bad["Cache-Control"], "no-store")
        self.assertEqual(info_bad["snapshot"]["version"], v2)
        self.assertTrue(info_bad["snapshot"]["stale"])
        self.assertTrue(info_bad["snapshot"]["degraded"])
        self.assertEqual(info_bad["data"]["total_draws"], 3)
        self.assertEqual(status_hist_bad, 200)
        self.assertEqual(hist_bad["snapshot"]["version"], v2)
        self.assertTrue(hist_bad["snapshot"]["stale"])

        # Remove file completely and advance past TTL -> degraded_missing_source, still preserves v2
        csv_path.unlink()
        self.monotonic_now[0] += 61.0
        status_r_missing, _, r_missing = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r_missing, 503)
        self.assertEqual(r_missing["data_status"], "degraded_missing_source")
        self.assertEqual(r_missing["snapshot"]["version"], v2)

        # Restore exact same v2 bytes and advance past TTL -> recovers cleanly to ready=200
        _write_csv(
            csv_path,
            [
                _make_row("2025-01-16", "111111", last2="11"),
                _make_row("2025-02-01", "111111", last2="11"),
                _make_row("2025-03-01", "333333", last2="33"),
            ],
        )
        self.monotonic_now[0] += 61.0
        status_r2_recovered, _, r2_recovered = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r2_recovered, 200)
        self.assertTrue(r2_recovered["ready"])
        self.assertEqual(r2_recovered["snapshot"]["version"], v2)
        self.assertFalse(r2_recovered["snapshot"]["stale"])
        self.assertIsNone(r2_recovered["snapshot"]["reload_error"])

        # Replace with a valid v3 file and advance past TTL -> swaps cleanly to v3
        _write_csv(
            csv_path,
            [
                _make_row("2025-01-16", "111111", last2="11"),
                _make_row("2025-02-01", "111111", last2="11"),
                _make_row("2025-03-01", "333333", last2="33"),
                _make_row("2025-04-16", "444444", last2="44"),
            ],
        )
        self.monotonic_now[0] += 61.0
        status_r3, _, r3 = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r3, 200)
        self.assertTrue(r3["ready"])
        self.assertFalse(r3["snapshot"]["stale"])
        self.assertFalse(r3["snapshot"]["degraded"])
        self.assertIsNone(r3["snapshot"]["reload_error"])
        self.assertEqual(r3["snapshot"]["total_draws"], 4)
        self.assertEqual(r3["snapshot"]["end_date"], "2025-04-16")

    def test_pinned_snapshot_policy_never_silently_swaps(self) -> None:
        csv_path = self.tmp_path / "pinned.csv"
        _write_csv(csv_path, [_make_row("2025-04-01", "777777", last2="77")])

        app = api_server.create_app(
            csv_path=csv_path,
            refresh_policy="pinned",
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
            eager_load=True,
        )

        status_r1, _, r1 = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r1, 200)
        pinned_version = r1["snapshot"]["version"]
        self.assertTrue(r1["snapshot"]["pinned"])
        self.assertEqual(r1["snapshot"]["refresh_policy"], "pinned")

        # Delete the file and advance clock well beyond any TTL
        csv_path.unlink()
        self.monotonic_now[0] += 100000.0

        status_r2, _, r2 = _wsgi_call(app, "GET", "/ready")
        status_hist, _, hist = _wsgi_call(app, "GET", "/api/history")
        status_gen, _, gen = _wsgi_call(app, "GET", "/api/generate", "mode=driven")

        self.assertEqual((status_r2, status_hist, status_gen), (200, 200, 200))
        self.assertEqual(r2["snapshot"]["version"], pinned_version)
        self.assertEqual(hist["snapshot"]["version"], pinned_version)
        self.assertEqual(gen["snapshot"]["version"], pinned_version)
        self.assertEqual(hist["cache_seconds"], 0)
        self.assertFalse(r2["snapshot"]["stale"])

    def test_max_data_age_days_marks_stale_readiness(self) -> None:
        csv_path = self.tmp_path / "aged.csv"
        _write_csv(csv_path, [_make_row("2025-03-01", "555555", last2="55")])

        # 2025-05-01 minus 2025-03-01 = 61 days (> 30)
        app = api_server.create_app(
            csv_path=csv_path,
            refresh_policy="ttl",
            refresh_interval_seconds=60,
            max_data_age_days=30,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
        )

        status_r, _, ready = _wsgi_call(app, "GET", "/ready")
        status_h, _, health = _wsgi_call(app, "GET", "/health")
        status_info, headers_info, info = _wsgi_call(app, "GET", "/api/info")

        self.assertEqual(status_h, 200)
        self.assertTrue(health["live"])
        self.assertFalse(health["ready"])
        self.assertEqual(health["data_status"], "stale")

        self.assertEqual(status_r, 503)
        self.assertEqual(ready["data_status"], "stale")
        self.assertEqual(ready["snapshot"]["latest_draw_age_days"], 61)
        self.assertTrue(ready["snapshot"]["stale"])

        self.assertEqual(status_info, 200)
        self.assertTrue(info["snapshot"]["stale"])
        self.assertEqual(headers_info["Cache-Control"], "no-store")

        # Update with a fresh draw within 30 days and advance past TTL -> ready 200
        _write_csv(
            csv_path,
            [
                _make_row("2025-03-01", "555555", last2="55"),
                _make_row("2025-04-16", "666666", last2="66"),
            ],
        )
        self.monotonic_now[0] += 61.0
        status_r_fresh, _, ready_fresh = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r_fresh, 200)
        self.assertTrue(ready_fresh["ready"])
        self.assertFalse(ready_fresh["snapshot"]["stale"])
        self.assertEqual(ready_fresh["snapshot"]["latest_draw_age_days"], 15)

    def test_configuration_validation(self) -> None:
        csv_path = self.tmp_path / "dummy.csv"
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, refresh_policy="invalid")
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, refresh_interval_seconds=-1)
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, refresh_interval_seconds=100000)
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, max_data_age_days=-5)
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, window_years=0)
        with self.assertRaises(ValueError):
            api_server.create_app(csv_path=csv_path, window_years=api_server.MAX_WINDOW_YEARS + 1)

    def test_environment_configuration_and_error_boundaries(self) -> None:
        csv_path = self.tmp_path / "env_fixture.csv"
        _write_csv(csv_path, [_make_row("2025-04-16", "888888", last2="88")])

        with mock.patch.dict(
            os.environ,
            {
                "LOTTERY_API_CSV_PATH": str(csv_path),
                "LOTTERY_API_REFRESH_POLICY": "pinned",
                "LOTTERY_API_MAX_DATA_AGE_DAYS": "30",
                "LOTTERY_API_WINDOW_YEARS": "2",
            },
            clear=False,
        ):
            app = api_server.create_app(
                today_provider=self._today,
                monotonic_clock=self._mono,
                wall_clock=self._wall,
            )

        status_r, _, ready = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r, 200)
        self.assertTrue(ready["snapshot"]["pinned"])
        self.assertEqual(ready["snapshot"]["sample"]["window_years"], 2)

        analysis = app.get_analysis()
        self.assertEqual(len(analysis.draws), 1)

        # Unhandled internal exception returns 500 JSON with CORS headers
        with mock.patch.object(app, "handle_request", side_effect=RuntimeError("boom")):
            status_500, headers_500, body_500 = _wsgi_call(app, "GET", "/api/info")
        self.assertEqual(status_500, 500)
        self.assertEqual(headers_500["Access-Control-Allow-Origin"], "*")
        self.assertEqual(body_500["error"], "Internal server error")
        self.assertIn("boom", body_500["message"])

        # Unavailable app.get_analysis() raises SnapshotLoadError
        missing_app = api_server.create_app(csv_path=self.tmp_path / "absent.csv")
        with self.assertRaises(api_server.SnapshotLoadError):
            missing_app.get_analysis()

        # Invalid integer env var raises ValueError
        with mock.patch.dict(
            os.environ,
            {"LOTTERY_API_REFRESH_INTERVAL_SECONDS": "not-an-int"},
            clear=False,
        ):
            with self.assertRaises(ValueError):
                api_server.create_app(csv_path=csv_path)

    def _app(self, csv_path: Path, **options: object) -> api_server.LotteryAPIApp:
        return api_server.create_app(
            csv_path=csv_path,
            today_provider=self._today,
            monotonic_clock=self._mono,
            wall_clock=self._wall,
            **options,
        )

    def test_unexpected_load_error_keeps_health_up_and_readiness_closed(self) -> None:
        csv_path = self.tmp_path / "live.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        app = self._app(csv_path, refresh_interval_seconds=60)
        _, _, before = _wsgi_call(app, "GET", "/ready")
        self.assertTrue(before["ready"])

        _write_csv(csv_path, [_make_row("2025-02-01", "222222")])
        self.monotonic_now[0] += 60.0
        with mock.patch.object(
            api_server, "_build_snapshot_from_bytes", side_effect=OverflowError("secret detail")
        ):
            status_r, _, ready = _wsgi_call(app, "GET", "/ready")
            status_h, _, health = _wsgi_call(app, "GET", "/health")
            status_i, _, info = _wsgi_call(app, "GET", "/api/info")

        self.assertEqual((status_h, status_r, status_i), (200, 503, 200))
        self.assertFalse(health["ready"])
        self.assertEqual(ready["data_status"], "degraded_load_error")
        self.assertIn("OverflowError", ready["reason"])
        self.assertNotIn("secret detail", ready["reason"])
        self.assertEqual(info["snapshot"]["version"], before["snapshot"]["version"])

        self.monotonic_now[0] += api_server.FAILED_LOAD_RETRY_SECONDS
        status_r, _, ready = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status_r, 200)
        self.assertEqual(ready["snapshot"]["end_date"], "2025-02-01")

    def test_earliest_representable_date_does_not_break_the_sample_window(self) -> None:
        csv_path = self.tmp_path / "ancient.csv"
        csv_path.write_text(",".join(FIELDNAMES) + "\n0002-01-01,123456,,,,,,,,\n", encoding="utf-8")
        app = self._app(csv_path)
        self.assertEqual(_wsgi_call(app, "GET", "/health")[0], 200)
        self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 503)

        # A complete draw satisfies the shared contract, so it loads without overflowing.
        _write_csv(csv_path, [_make_row("0002-01-01", "123456")])
        self.monotonic_now[0] += api_server.FAILED_LOAD_RETRY_SECONDS
        self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 200)

    def test_failed_first_load_is_retried_promptly_then_policy_applies(self) -> None:
        for policy in ("ttl", "pinned"):
            with self.subTest(policy=policy):
                csv_path = self.tmp_path / f"late-{policy}.csv"
                app = self._app(csv_path, refresh_policy=policy)
                self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 503)

                _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
                self.monotonic_now[0] += api_server.FAILED_LOAD_RETRY_SECONDS - 1
                self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 503)
                self.monotonic_now[0] += 1
                status, _, ready = _wsgi_call(app, "GET", "/ready")
                self.assertEqual(status, 200)

                # Once loaded, the short retry no longer applies.
                _write_csv(csv_path, [_make_row("2025-02-01", "222222")])
                self.monotonic_now[0] += api_server.FAILED_LOAD_RETRY_SECONDS
                _, _, later = _wsgi_call(app, "GET", "/ready")
                self.assertEqual(later["snapshot"]["version"], ready["snapshot"]["version"])

    def test_retry_never_waits_longer_than_a_shorter_ttl(self) -> None:
        csv_path = self.tmp_path / "short.csv"
        app = self._app(csv_path, refresh_interval_seconds=1)
        self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 503)
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        self.monotonic_now[0] += 1
        self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 200)

    def test_malformed_quoting_never_replaces_good_data(self) -> None:
        good_text = ",".join(FIELDNAMES) + "\n" + ",".join(
            f'"{value}"' for value in _make_row("2025-01-16", "111111", last2="99").values()
        )
        corruptions = {
            "joined": good_text.replace('"99"', '"0"6'),
            "unclosed": good_text[:-1],
        }
        for name, corrupt in corruptions.items():
            with self.subTest(case=name):
                csv_path = self.tmp_path / f"{name}.csv"
                csv_path.write_text(good_text, encoding="utf-8")
                app = self._app(csv_path, refresh_interval_seconds=60)
                _, _, before = _wsgi_call(app, "GET", "/ready")
                self.assertTrue(before["ready"])

                csv_path.write_text(corrupt, encoding="utf-8")
                self.monotonic_now[0] += 60
                status, _, ready = _wsgi_call(app, "GET", "/ready")
                _, _, history = _wsgi_call(app, "GET", "/api/history")
                self.assertEqual(status, 503)
                self.assertEqual(ready["data_status"], "degraded_malformed_replacement")
                self.assertEqual(ready["snapshot"]["version"], before["snapshot"]["version"])
                self.assertEqual(history["data"]["last2"]["hot"], ["99"])

    def _blocked_build(self) -> tuple[threading.Event, threading.Event, object]:
        """Return (entered, release, patcher) that stalls dataset loading until released."""
        entered, release = threading.Event(), threading.Event()
        real_build = api_server._build_snapshot_from_bytes

        def stalled(**kwargs: object) -> api_server.DatasetSnapshot:
            entered.set()
            release.wait(10)
            return real_build(**kwargs)

        return entered, release, mock.patch.object(
            api_server, "_build_snapshot_from_bytes", side_effect=stalled
        )

    def test_liveness_answers_while_a_reload_is_stalled(self) -> None:
        csv_path = self.tmp_path / "slow.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        app = self._app(csv_path, refresh_interval_seconds=60, eager_load=True)
        old_version = _wsgi_call(app, "GET", "/ready")[2]["snapshot"]["version"]
        server = app.make_server(host="127.0.0.1", port=0, quiet=True)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), serving.join(2)))
        base = f"http://127.0.0.1:{server.server_address[1]}"

        _write_csv(csv_path, [_make_row("2025-02-01", "222222")])
        self.monotonic_now[0] += 60
        results: list[dict] = []

        def fetch_ready() -> None:
            with urlopen(f"{base}/ready", timeout=15) as resp:
                results.append(json.loads(resp.read()))

        entered, release, patcher = self._blocked_build()
        reader = threading.Thread(target=fetch_ready, daemon=True)
        with patcher:
            reader.start()
            try:
                self.assertTrue(entered.wait(5))
                for path in ("/health", "/health/live"):
                    with urlopen(f"{base}{path}", timeout=1) as resp:
                        health = json.loads(resp.read())
                    self.assertEqual(health["snapshot"]["version"], old_version)
                    self.assertTrue(health["refresh_due"])
            finally:
                release.set()
                reader.join(5)

        self.assertEqual(results[0]["snapshot"]["end_date"], "2025-02-01")
        _, _, health = _wsgi_call(app, "GET", "/health")
        self.assertEqual(health["snapshot"]["end_date"], "2025-02-01")
        self.assertFalse(health["refresh_due"])

    def test_health_never_starts_a_load(self) -> None:
        csv_path = self.tmp_path / "cold.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        app = self._app(csv_path)
        with mock.patch.object(
            app.snapshot_manager, "_attempt_load", side_effect=AssertionError("loaded")
        ):
            status, _, health = _wsgi_call(app, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertFalse(health["ready"])
        self.assertTrue(health["refresh_due"])

    def test_run_accepts_liveness_requests_before_a_slow_first_load(self) -> None:
        csv_path = self.tmp_path / "slow-start.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        app = self._app(csv_path)
        bound, servers = threading.Event(), []
        real_make_server = app.make_server

        def capture_server(**kwargs: object) -> api_server.ThreadingWSGIServer:
            servers.append(real_make_server(**kwargs))
            bound.set()
            return servers[0]

        entered, release, patcher = self._blocked_build()
        with patcher, mock.patch.object(app, "make_server", side_effect=capture_server):
            running = threading.Thread(
                target=app.run, kwargs={"host": "127.0.0.1", "port": 0, "quiet": True}, daemon=True
            )
            running.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(bound.wait(1), "server was not bound during the first load")
                port = servers[0].server_address[1]
                with urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
                    self.assertFalse(json.loads(resp.read())["ready"])
            finally:
                release.set()
                if bound.wait(5):
                    servers[0].shutdown()
                running.join(5)
        self.assertFalse(running.is_alive())

    def test_retry_delay_and_failure_time_start_when_a_slow_load_fails(self) -> None:
        csv_path = self.tmp_path / "slow-fail.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])

        def slow_failure(**_kwargs: object) -> None:
            self.monotonic_now[0] += 6
            self.wall_now[0] += datetime.timedelta(seconds=6)
            raise api_server.SnapshotLoadError("bad data")

        for ttl, expected_loads in ((3600, 1), (1, 1), (0, 4)):
            with self.subTest(ttl=ttl):
                app = self._app(csv_path, refresh_interval_seconds=ttl)
                with mock.patch.object(
                    api_server, "_build_snapshot_from_bytes", side_effect=slow_failure
                ) as build:
                    for _ in range(4):
                        self.assertEqual(_wsgi_call(app, "GET", "/ready")[0], 503)
                    self.assertEqual(build.call_count, expected_loads)
                    state = app.snapshot_manager.peek_state()
                    self.assertEqual(
                        state.last_reload_failed_at, self.wall_now[0].strftime("%Y-%m-%dT%H:%M:%SZ")
                    )
                    self.monotonic_now[0] += min(ttl, api_server.FAILED_LOAD_RETRY_SECONDS)
                    _wsgi_call(app, "GET", "/ready")
                    self.assertEqual(build.call_count, expected_loads + 1)

    def test_cache_lifetime_ends_at_the_next_refresh(self) -> None:
        csv_path = self.tmp_path / "cache.csv"
        _write_csv(csv_path, [_make_row("2025-01-16", "111111")])
        app = self._app(csv_path)
        for elapsed, seconds in ((0, 3600), (3599, 1), (0.5, 0)):
            self.monotonic_now[0] += elapsed
            _, headers, history = _wsgi_call(app, "GET", "/api/history")
            self.assertEqual(history["cache_seconds"], seconds)
            self.assertEqual(
                headers["Cache-Control"],
                f"public, max-age={seconds}" if seconds else "no-store",
            )

        csv_path.write_text("bad", encoding="utf-8")
        self.monotonic_now[0] += 1
        _, headers, history = _wsgi_call(app, "GET", "/api/history")
        self.assertTrue(history["snapshot"]["stale"])
        self.assertEqual((headers["Cache-Control"], history["cache_seconds"]), ("no-store", 0))

    def test_cache_lifetime_ends_when_data_becomes_too_old(self) -> None:
        csv_path = self.tmp_path / "aging.csv"
        _write_csv(csv_path, [_make_row("2025-04-16", "111111")])  # 15 days old on 2025-05-01
        # Ten minutes before local midnight, which is when the data age increases.
        self.wall_now[0] = datetime.datetime(2025, 5, 1, 23, 50).astimezone()

        def cache_seconds(max_age: int) -> tuple[str, int]:
            app = self._app(csv_path, max_data_age_days=max_age)
            _, headers, history = _wsgi_call(app, "GET", "/api/history")
            return headers["Cache-Control"], history["cache_seconds"]

        self.assertEqual(cache_seconds(15), ("public, max-age=600", 600))
        self.assertEqual(cache_seconds(16), ("public, max-age=3600", 3600))
        self.assertEqual(cache_seconds(10**12), ("public, max-age=3600", 3600))
        self.assertEqual(cache_seconds(14), ("no-store", 0))

    def test_source_metadata_describes_the_file_that_was_read(self) -> None:
        csv_path = self.tmp_path / "swapped.csv"
        generations: dict[str, tuple[str, int]] = {}

        def publish() -> None:
            number = len(generations) + 1
            staged = self.tmp_path / "staged.csv"
            _write_csv(
                staged,
                [_make_row(f"2025-01-{day:02d}", f"{number:06d}") for day in range(1, number + 1)],
            )
            mtime = 1_700_000_000 + number * 3600
            os.utime(staged, (mtime, mtime))
            generations[f"{number:06d}"] = (
                datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                os.path.getsize(staged),
            )
            os.replace(staged, csv_path)

        real_stat = Path.stat

        def stat_then_swap(path: Path, **kwargs: object) -> os.stat_result:
            result = real_stat(path, **kwargs)
            if path == csv_path:
                publish()
            return result

        publish()
        app = self._app(csv_path)
        with mock.patch.object(Path, "stat", stat_then_swap):
            snapshot = app.snapshot_manager.get_state().snapshot
        self.assertEqual(
            (snapshot.source_mtime, snapshot.source_size),
            generations[snapshot.all_draws[0]["first"]],
        )

        # Rewriting identical bytes keeps the version but reports the new file time.
        os.utime(csv_path, (1_710_000_000, 1_710_000_000))
        self.monotonic_now[0] += 3600
        current = app.snapshot_manager.get_state().snapshot
        self.assertEqual(current.source_mtime, "2024-03-09T16:00:00Z")

    def _contract_cases(self) -> dict[str, tuple[bool, str]]:
        """Return {case: (accepted, csv_text)} for the raw dataset contract."""
        header = ",".join(FIELDNAMES)

        def text(*rows: dict[str, str], head: str = header) -> str:
            lines = [",".join(f'"{row[name]}"' for name in FIELDNAMES) for row in rows]
            return "\n".join([head, *lines]) + "\n"

        good = _make_row("2025-01-16", "111111")
        later = _make_row("2025-02-01", "222222")
        cases = {
            "valid": (True, text(good, later)),
            "crlf": (True, text(good, later).replace("\n", "\r\n")),
            "padded_cells": (True, text({**good, "date": " 2025-01-16 ", "last2": " 12 "})),
            "leading_zero_wraparound": (True, text(_make_row("2025-01-16", "000000"))),
            "last_pre_reform_day": (True, text(_make_row("2015-08-31", "111111"))),
            "first_post_reform_day": (True, text(_make_row("2015-09-01", "111111"))),
            "blank_lines": (True, text(good, later).replace("\n", "\n\n")),
            "line_break_padding": (True, text({**good, "last2": "12\n"})),
            "no_final_newline": (True, text(good).rstrip("\n")),
            "text_after_closing_quote": (False, text(good).replace('"12"', '"1"2')),
            "text_after_empty_quotes": (False, text(good).replace('"12"', '""12')),
            "space_after_closing_quote": (False, text(good).replace('"12"', '"12" ')),
            "quote_inside_plain_cell": (False, text(good).replace('"12"', '1"2')),
            "escaped_quote": (False, text(good).replace('"12"', '"1""2"')),
            "unclosed_quote_at_end": (False, text(good).rstrip("\n").rstrip('"')),
            "malformed_header_quote": (False, text(good, head=header.replace("date", '"da"te'))),
            "today": (True, text(_make_row("2025-05-01", "111111"))),
            "leap_day": (True, text(_make_row("2024-02-29", "111111"))),
            "tomorrow": (False, text(_make_row("2025-05-02", "111111"))),
            "unsorted": (False, text(later, good)),
            "duplicate_date": (False, text(good, good)),
            "bom": (False, "\ufeff" + text(good)),
            "duplicate_column": (False, text(good, head=header.replace("near1", "first"))),
            "extra_duplicate_column": (
                False,
                "\n".join(line + ',"111111"' for line in text(good).splitlines()).replace(
                    'near1,"111111"', "near1,first"
                ),
            ),
            "unexpected_column": (False, header + ",note\n" + text(good).split("\n")[1] + ",x\n"),
            "padded_header": (False, text(good, head=header.replace("first", " first"))),
            "stripped_leading_zero": (False, text({**good, "first": "11111"})),
            "full_width_digits": (False, text({**good, "last2": "\uff11\uff12"})),
            "empty_token": (False, text({**good, "last3b": "456,"})),
            "only_first_prize": (
                False,
                text({**dict.fromkeys(FIELDNAMES, ""), "date": "2025-01-16", "first": "111111"}),
            ),
            "missing_fifth": (False, text({**good, "fifth": ""})),
            "wrong_near1": (False, text({**good, "near1": "111110,111113"})),
            "repeated_near1": (False, text({**good, "near1": "111110,111110"})),
            "pre_reform_counts_after_reform": (
                False,
                text({**_make_row("2015-08-31", "111111"), "date": "2015-09-01"}),
            ),
        }
        for bad_date in (
            "", "2025-1-16", "20250116", "2025/01/16", "16-01-2025", "2025-02-29",
            "2025-13-01", "0000-01-01", "2025-W03-4", "2025-01-16T00:00:00",
            "\uff12\uff10\uff12\uff15-01-16",
        ):
            cases[f"date {bad_date!r}"] = (False, text({**good, "date": bad_date}))
        return cases

    def test_dataset_contract_accepts_and_rejects_expected_files(self) -> None:
        for name, (accepted, content) in self._contract_cases().items():
            with self.subTest(case=name):
                csv_path = self.tmp_path / "contract.csv"
                csv_path.write_bytes(content.encode("utf-8"))
                app = self._app(csv_path)
                status_h, _, _ = _wsgi_call(app, "GET", "/health")
                status_r, _, ready = _wsgi_call(app, "GET", "/ready")
                self.assertEqual(status_h, 200)
                self.assertEqual(status_r, 200 if accepted else 503, ready["reason"])

    @unittest.skipUnless(
        hasattr(validators, "validate_rows_integrity"),
        "needs the strict validators from issue #19",
    )
    def test_dataset_contract_matches_shared_validators(self) -> None:
        for name, (accepted, content) in self._contract_cases().items():
            with self.subTest(case=name):
                csv_path = self.tmp_path / "contract.csv"
                csv_path.write_bytes(content.encode("utf-8"))
                try:
                    validators.validate_csv_integrity(csv_path, today=self.today)
                    shared_accepts = True
                except (ValueError, csv.Error):
                    shared_accepts = False
                self.assertEqual(shared_accepts, accepted)

    def test_committed_dataset_satisfies_the_contract(self) -> None:
        csv_path = Path(__file__).resolve().parent.parent / "lottery_results.csv"
        app = api_server.create_app(csv_path=csv_path)
        status, _, ready = _wsgi_call(app, "GET", "/ready")
        self.assertEqual(status, 200, ready["reason"])


if __name__ == "__main__":
    unittest.main()
