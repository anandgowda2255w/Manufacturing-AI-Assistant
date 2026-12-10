"""RequestBundledRepository: one daily-view evaluation per window, shared by every view-based metric.

Real-data parity (scripts/e2e/validate_request_bundles.py, FactoryDB server, read-only) - every value identical
to the original per-metric SQL: HMC-2 2025-03-01..14 (11 checks, 54.7 s -> 7.4 s), HMC-2 shift window
2025-03-11 07:00..03-13 15:30 (11.0 s -> 1.5 s), NOVA-02 2024-11 (111.1 s -> 14.8 s).
"""
from datetime import datetime

import pytest

from factory_data.errors import SourceRangeNeedsDailyViews
from factory_data.request_bundles import RequestBundledRepository
from factory_data.window import TimeWindow
from tests.factory_data_p2.test_aggregates import Inner, M, day_bundle


class CountingInner(Inner):
    def __init__(self):
        super().__init__()
        self.calls = []

    def view_day_bundles(self, m, days, lo, hi, known_views=None):
        self.calls.append((list(days), lo, hi))
        return {d: day_bundle(d) for d in days}


def window(days):
    start = datetime(2025, 3, 1)
    return TimeWindow(start, datetime(2025, 3, days, 23, 59, 59))


def test_all_view_metrics_share_one_evaluation():
    inner = CountingInner()
    repo = RequestBundledRepository(inner, max_days=93, chunk_days=14)
    w = window(10)
    repo.time_and_part_count(M, w)
    repo.status_seconds(M, w, "12")
    repo.status_seconds(M, w, "13")
    repo.downtime_seconds_by_code(M, w)
    repo.downtime_seconds_for_code(M, w, "2")
    repo.downtime_seconds_for_code(M, w, "3")
    repo.sop_rows(M, w)
    repo.counter_diagnostics(M, w)
    repo.setup_episode_count(M, w)
    assert len(inner.calls) == 1                       # was one full view evaluation per metric
    days, lo, hi = inner.calls[0]
    assert len(days) == 10 and lo == w.start and hi == w.end   # the window's exact bounds, not whole days


def test_window_is_split_into_chunks_with_identical_bounds():
    inner = CountingInner()
    repo = RequestBundledRepository(inner, max_days=93, chunk_days=14)
    w = window(31)
    repo.status_seconds(M, w, "12")
    assert [len(c[0]) for c in inner.calls] == [14, 14, 3]
    assert all((c[1], c[2]) == (w.start, w.end) for c in inner.calls)


def test_sums_equal_per_day_additivity():
    inner = CountingInner()
    repo = RequestBundledRepository(inner, max_days=93)
    w = window(4)
    # day_bundle: 4 status-12 samples per day, frequency 5 s
    assert repo.status_seconds(M, w, "12") == 4 * 4 * 5
    assert repo.downtime_seconds_by_code(M, w) == {"2": 4 * 4 * 5}


def test_over_limit_raises_before_any_query():
    inner = CountingInner()
    repo = RequestBundledRepository(inner, max_days=20)
    with pytest.raises(SourceRangeNeedsDailyViews) as exc:
        repo.status_seconds(M, window(31), "12")
    assert inner.calls == []
    assert "31 days" in str(exc.value.public_message)
    assert repo.covers(M, window(20)) and not repo.covers(M, window(21))


def test_memo_expires_and_distinct_windows_are_not_shared():
    inner, now = CountingInner(), [0.0]
    repo = RequestBundledRepository(inner, max_days=93, ttl_seconds=60, clock=lambda: now[0])
    repo.status_seconds(M, window(5), "12")
    repo.status_seconds(M, window(6), "12")             # different bounds -> its own evaluation
    assert len(inner.calls) == 2
    now[0] = 61
    repo.status_seconds(M, window(5), "12")             # expired -> re-read (late-arriving rows)
    assert len(inner.calls) == 3


def test_ineligible_machine_uses_original_methods():
    from dataclasses import replace

    class Original(CountingInner):
        def status_seconds(self, m, w, code):
            return "original"

    inner = Original()
    repo = RequestBundledRepository(inner, max_days=93)
    assert repo.status_seconds(replace(M, time_calculation_type=3), window(3), "12") == "original"
    assert inner.calls == []
