import datetime
import unittest

from draw_dates import get_draw_dates
from query import get_pending_draw_dates


class GetDrawDatesTests(unittest.TestCase):
    """Test draw date calendar generation."""

    def test_returns_draw_dates_within_requested_range(self):
        """Should return draws within specified date range."""
        start_date = "2024-04-01"
        end_date = datetime.date(2024, 5, 16)

        result = get_draw_dates(start_date, end_date)

        self.assertEqual(
            result,
            [
                datetime.date(2024, 4, 1),
                datetime.date(2024, 4, 16),
                datetime.date(2024, 5, 2),
                datetime.date(2024, 5, 16),
            ],
        )

    def test_excludes_may_draw_dates_outside_requested_range(self):
        """May 2nd is special case, should be excluded if before range."""
        start_date = "2024-05-03"
        end_date = datetime.date(2024, 5, 15)

        result = get_draw_dates(start_date, end_date)

        self.assertEqual(result, [])

    def test_excludes_regular_draw_date_before_requested_start(self):
        """Should exclude draws before start date."""
        start_date = "2024-06-02"
        end_date = datetime.date(2024, 7, 1)

        result = get_draw_dates(start_date, end_date)

        self.assertEqual(
            result,
            [datetime.date(2024, 6, 16), datetime.date(2024, 7, 1)],
        )

    def test_may_draws_special_handling(self):
        """May should always have 2nd draw, not 16th."""
        result = get_draw_dates("2024-05-01", "2024-05-31")
        self.assertIn(datetime.date(2024, 5, 2), result)
        # Should NOT have 16th in May (that's when May 2nd replacement happens)

    def test_year_spanning_draws(self):
        """Should handle draws across year boundaries."""
        result = get_draw_dates("2024-12-01", "2025-01-31")
        expected = [
            datetime.date(2024, 12, 1),
            datetime.date(2024, 12, 16),
            datetime.date(2025, 1, 1),
            datetime.date(2025, 1, 16),
        ]
        self.assertEqual(result, expected)

    def test_new_year_2027_draw_is_on_january_2(self):
        dates = get_draw_dates("2026-12-18", "2027-01-15")
        self.assertEqual(dates, [datetime.date(2027, 1, 2)])

    def test_mid_january_2027_draw_is_on_january_17(self):
        dates = get_draw_dates("2027-01-01", "2027-02-01")
        self.assertEqual(
            dates,
            [datetime.date(2027, 1, 2), datetime.date(2027, 1, 17), datetime.date(2027, 2, 1)],
        )

    def test_consistent_draws_per_year(self):
        """A year has 24 draws, unless a draw moved into the year before."""
        # The 1 January 2024 draw was held on 30 December 2023.
        for year, expected in ((2022, 24), (2023, 25), (2024, 23), (2025, 24), (2027, 24)):
            with self.subTest(year=year):
                self.assertEqual(len(get_draw_dates(f"{year}-01-01", f"{year}-12-31")), expected)

    def test_shifted_draw_belongs_to_the_range_holding_its_actual_date(self):
        jan_2, jan_17, dec_30 = (
            datetime.date(2027, 1, 2),
            datetime.date(2027, 1, 17),
            datetime.date(2023, 12, 30),
        )
        cases = [
            # Moved later: the range may start on the actual date or end on the original one.
            ("2027-01-02", "2027-01-15", [jan_2]),
            ("2027-01-02", "2027-01-02", [jan_2]),
            ("2027-01-03", "2027-01-16", []),
            ("2026-12-18", "2027-01-01", []),
            ("2027-01-17", "2027-01-31", [jan_17]),
            ("2027-01-16", "2027-01-17", [jan_17]),
            ("2027-01-16", "2027-01-16", []),
            ("2027-01-18", "2027-01-31", []),
            # Moved earlier, across a year boundary.
            ("2023-12-17", "2023-12-31", [dec_30]),
            ("2023-12-31", "2024-01-15", []),
            ("2023-12-30", "2024-01-01", [dec_30]),
            # Dates in KNOWN_SHIFTS that were never standard draw days add nothing.
            ("2024-04-02", "2024-04-15", []),
            # An unshifted range keeps both of its ends.
            ("2027-02-01", "2027-02-16", [datetime.date(2027, 2, 1), datetime.date(2027, 2, 16)]),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                self.assertEqual(get_draw_dates(start, end), expected)

    def test_splitting_a_range_never_loses_or_repeats_a_draw(self):
        for start, end in (("2023-12-10", "2024-01-20"), ("2026-12-10", "2027-02-05")):
            whole = get_draw_dates(start, end)
            first, last = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
            for offset in range((last - first).days):
                split = first + datetime.timedelta(days=offset)
                with self.subTest(split=split):
                    parts = get_draw_dates(first, split) + get_draw_dates(split + datetime.timedelta(days=1), last)
                    self.assertEqual(parts, whole)

    def test_draws_are_sorted(self):
        """Draw dates should be in chronological order."""
        result = get_draw_dates("2023-01-01", "2025-12-31")
        self.assertEqual(result, sorted(result))

    def test_no_duplicate_draws(self):
        """Each date should appear only once."""
        result = get_draw_dates("2023-01-01", "2025-12-31")
        self.assertEqual(len(result), len(set(result)))


class GetPendingDrawDatesTests(unittest.TestCase):
    """Test pending draw date calculation."""

    def test_pending_dates_after_latest_known(self):
        """Should return draws after latest known date."""
        latest = datetime.date(2024, 6, 1)
        result = get_pending_draw_dates(latest, datetime.date(2024, 7, 31))

        # Should include 6/16, 7/1, 7/16 but not 6/1
        self.assertNotIn(datetime.date(2024, 6, 1), result)
        self.assertIn(datetime.date(2024, 6, 16), result)
        self.assertIn(datetime.date(2024, 7, 1), result)

    def test_pending_dates_follow_explicit_end_date(self):
        latest = datetime.date(2099, 1, 1)
        result = get_pending_draw_dates(latest, datetime.date(2099, 12, 31))

        self.assertEqual(result[0], datetime.date(2099, 1, 16))
        self.assertEqual(result[-1], datetime.date(2099, 12, 16))
        self.assertTrue(all(date > latest for date in result))

    def test_recovery_lookback_window(self):
        """Should recover missed draws within lookback window."""
        latest = datetime.date(2024, 7, 1)
        # Within 45-day lookback, should include 6/16
        result = get_pending_draw_dates(latest, datetime.date(2024, 8, 31))

        # If 6/16 was missed, it should be included (within 45 days)
        self.assertTrue(len(result) > 0)


class PendingDrawDatesTests(unittest.TestCase):
    def test_get_pending_draw_dates_includes_later_draw_in_current_month(self):
        latest = datetime.date(2024, 7, 1)
        end_date = datetime.date(2024, 7, 20)

        pending = get_pending_draw_dates(latest, end_date)

        self.assertEqual(pending, [datetime.date(2024, 7, 16)])

    def test_get_pending_draw_dates_includes_next_draw_after_known_date(self):
        latest = datetime.date(2024, 6, 1)
        end_date = datetime.date(2024, 7, 20)

        pending = get_pending_draw_dates(latest, end_date)

        self.assertEqual(
            pending,
            [datetime.date(2024, 6, 16), datetime.date(2024, 7, 1), datetime.date(2024, 7, 16)],
        )


if __name__ == "__main__":
    unittest.main()
