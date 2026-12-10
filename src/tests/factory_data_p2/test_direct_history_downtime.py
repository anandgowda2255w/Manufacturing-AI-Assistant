from datetime import datetime
import threading

from factory_data.postgres_repository import PostgresRepository
from factory_data.settings import FactorySettings
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import machine


def test_direct_history_aggregate_is_parameterized_inclusive_and_uses_configured_frequency():
    repo = object.__new__(PostgresRepository)
    repo._cached = FactorySettings(frequency_seconds=5, max_diff_part_count=1000,
                                   oee_perf_calc=0, default_msg_seconds=60,
                                   frequency_seconds_raw=1)
    repo._tls = threading.local()
    captured = {}

    def query(statement, params):
        captured["statement"] = statement
        captured["params"] = params
        # (status, commondowntime, samples, non-null codes) from one scan
        return [("11", None, 3, 0), ("11", "2", 1, 1), ("12", "2", 2, 2), ("12", "NA", 1, 1),
                ("12", None, 1, 0)]

    repo._q = query
    window = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 2, 6))
    result = repo.direct_history_downtime(machine("M-1"), window)

    # status seconds count every sample; a NULL code keeps FactoryDB's zero-count group
    assert result == {"status_seconds_by_status": {"11": 20, "12": 20},
                      "downtime_seconds_by_code": {"2": 10, "NA": 5, "None": 0}}
    sql = captured["statement"]
    assert "timestamp1 >= %s AND timestamp1 <= %s" in sql          # inclusive FactoryDB bounds
    assert "count(*)" in sql and "count(commondowntime)" in sql
    assert "GROUP BY status, commondowntime" in sql
    assert "UNION" not in sql                                  # one heap scan, not two
    assert captured["params"] == ("M-1", window.start, window.end)


def test_direct_history_aggregate_rejects_wrong_history_type():
    repo = object.__new__(PostgresRepository)
    repo._cached = FactorySettings(frequency_seconds=5, max_diff_part_count=1000,
                                   oee_perf_calc=0, default_msg_seconds=60,
                                   frequency_seconds_raw=1)
    repo._tls = threading.local()
    try:
        repo.direct_history_downtime(machine("M-2", history_type=2),
                                     TimeWindow(datetime(2026, 10, 1), datetime(2026, 10, 2)))
    except ValueError as exc:
        assert "only valid for history type 1" in str(exc)
    else:
        raise AssertionError("history type 2 must not use the direct type-1 query")


def test_long_direct_history_is_read_in_exact_non_overlapping_slices():
    repo = object.__new__(PostgresRepository)
    repo._cached = FactorySettings(frequency_seconds=1, max_diff_part_count=1000,
                                   oee_perf_calc=0, default_msg_seconds=60,
                                   frequency_seconds_raw=1)
    repo._tls = threading.local()
    calls = []
    repo._q = lambda statement, params: calls.append((statement, params)) or [("12", "2", 1, 1)]
    window = TimeWindow(datetime(2023, 1, 12), datetime(2026, 6, 26))
    result = repo.direct_history_downtime(machine("M-1"), window)
    assert len(calls) > 1
    # contiguous: each slice starts where the previous ended; only the last is inclusive
    for (s1, p1), (s2, p2) in zip(calls, calls[1:]):
        assert p1[2] == p2[1] and "timestamp1 < %s" in s1
    assert calls[0][1][1] == window.start and calls[-1][1][2] == window.end
    assert "timestamp1 <= %s" in calls[-1][0]
    assert result["status_seconds_by_status"] == {"12": len(calls)}       # slices are summed


def test_inline_view_range_beyond_timeout_budget_fails_fast(monkeypatch):
    from factory_data.errors import SourceRangeNeedsDailyViews, error_code
    monkeypatch.setenv("MFGAI_MAX_INLINE_VIEW_DAYS", "10")
    repo = object.__new__(PostgresRepository)
    repo._q = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not query"))
    try:
        repo._union_days("M-1", TimeWindow(datetime(2025, 1, 1), datetime(2025, 3, 1)), "status",
                         known_views=[], check_source_history=False)
    except SourceRangeNeedsDailyViews as exc:
        assert error_code(exc) == "DAILY_VIEWS_REQUIRED_FOR_RANGE"
    else:
        raise AssertionError("a range beyond the inline budget must not be executed")
