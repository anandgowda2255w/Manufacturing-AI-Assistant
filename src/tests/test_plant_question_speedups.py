"""Speed-up for long plant-wide questions (1 Dec 2026), with unchanged results: the "before the machine's first
record" test is worked out once per machine instead of once per day."""
from datetime import date, datetime, timedelta

import pytest

from factory_data.aggregates import AggregatedRepository
from factory_data.window import TimeWindow


# ---- the first-record cut-off ----

@pytest.mark.parametrize("first", [datetime(2026, 6, 25, 0, 0, 0), datetime(2026, 6, 25, 0, 0, 1),
                                   datetime(2026, 6, 25, 13, 45), datetime(2026, 1, 1, 23, 59, 59)])
def test_cut_off_matches_the_per_day_rule(first):
    repo = AggregatedRepository.__new__(AggregatedRepository)
    repo._first_record = lambda machine_id: first
    for d in (first.date() + timedelta(days=i) for i in range(-4, 3)):
        old_rule = datetime.combine(d + timedelta(days=1), datetime.min.time()) < first
        assert repo._before_history("M01", d) is old_rule, (first, d)


def test_no_first_record_means_no_known_empty_days():
    repo = AggregatedRepository.__new__(AggregatedRepository)
    repo._first_record = lambda machine_id: None
    assert repo._last_empty_day("M01") is None and repo._before_history("M01", date(2020, 1, 1)) is False


def test_window_days_are_unchanged():
    w = TimeWindow(datetime(2026, 11, 28, 7), datetime(2026, 12, 2, 7))
    assert w.days() == [date(2026, 11, 28), date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1),
                        date(2026, 12, 2)]
    assert TimeWindow(datetime(2026, 11, 28, 7), datetime(2026, 11, 28, 9)).days() == [date(2026, 11, 28)]
