"""view_day_bundles reads an inline view day only up to the first sample after the 15-minute bucket of ``hi``
(_BOUNDED_DAY_END_SQL). These tests prove the rows it returns equal those of the full-day evaluation.

The SQL-shape test always runs. The parity test runs read-only against the real FactoryDB database and is opt-in:
set MFGAI_RUN_SOURCE_PARITY=1 (with MFGAI_FACTORY_DSN configured, as for the app).
"""
import os
from datetime import date, datetime, time, timedelta

import pytest

from factory_data import postgres_repository as pr

# Same placeholder contract as _BOUNDED_DAY_END_SQL, but always the full view day: the pre-change behaviour.
FULL_DAY_END_SQL = ("CASE WHEN %s::text IS NULL OR day_list.hi IS NULL THEN NULL "
                    "ELSE day_list.d::timestamp + interval '1 day' END")


def test_bounded_sql_keeps_the_view_template_and_placeholder_contract():
    assert pr._BOUNDED_DAY_END_SQL.count("%s") == FULL_DAY_END_SQL.count("%s") == 1
    assert pr._BOUNDED_INLINE_DAILY_VIEW_SQL.count("%s") == 1                 # only the machine id remains
    assert "day_ref.day_end" in pr._BOUNDED_INLINE_DAILY_VIEW_SQL
    # identical to the unbounded inline SELECT apart from the upper source bound
    assert pr._BOUNDED_INLINE_DAILY_VIEW_SQL.replace(
        "day_ref.day_end", "(day_ref.day_start::timestamp + interval '1 day')") == pr._INLINE_DAILY_VIEW_SQL


@pytest.fixture(scope="module")
def source():
    if os.environ.get("MFGAI_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set MFGAI_RUN_SOURCE_PARITY=1 to compare against the real FactoryDB database (read-only)")
    from dotenv import dotenv_values
    from factory_data.factory import build_repository_from_env
    # tests/conftest.py rewrites the MFGAI_* process environment for unit tests; use the app's own .env instead
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    env.setdefault("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "180000")
    repo = build_repository_from_env(env)
    inner = getattr(repo, "_inner", repo)
    inner._parity_env = env
    return inner


def _normalise(bundles):
    return {k: sorted(map(repr, rows)) for k, rows in bundles.items()}


def _both(repo, m, days, lo, hi, cut=None, monkeypatch=None):
    bounded = repo.view_day_bundles(m, days, lo, hi, known_views=[], cut=cut)
    monkeypatch.setattr(pr, "_BOUNDED_DAY_END_SQL", FULL_DAY_END_SQL)
    try:
        full = repo.view_day_bundles(m, days, lo, hi, known_views=[], cut=cut)
    finally:
        monkeypatch.undo()
    return _normalise(bounded), _normalise(full)


def test_bounded_day_equals_full_day_evaluation(source, monkeypatch):
    machines = [m for m in source.list_machines()][:6]
    assert machines
    today = date.today()
    closed = today - timedelta(days=2)
    d0 = datetime.combine(closed, time())
    cases = [
        ([today], d0 + timedelta(days=1), datetime.combine(today, time())),     # period ending at midnight (live day)
        ([closed], d0, d0 + timedelta(hours=10, minutes=7, seconds=33)),        # inside a bucket
        ([closed], d0, d0 + timedelta(hours=7)),                                # exactly on a bucket edge
        ([closed], d0, d0 + timedelta(hours=23, minutes=59, seconds=59)),       # last bucket of the day
        ([closed], d0, d0 + timedelta(days=1)),                                 # whole day: unchanged branch
        ([closed - timedelta(days=1), closed], d0 - timedelta(days=1), d0 + timedelta(hours=6, minutes=1)),
    ]
    compared = 0
    for m in machines:
        for days, lo, hi in cases:
            bounded, full = _both(source, m, days, lo, hi, monkeypatch=monkeypatch)
            assert bounded == full, (m.machine_id, days, lo, hi)
            compared += sum(len(v) for v in full.values())
        bounded, full = _both(source, m, [closed], d0, d0 + timedelta(days=1), cut=time(7), monkeypatch=monkeypatch)
        assert bounded == full, (m.machine_id, "halves")
    assert compared > 0                                                         # the data actually had rows


def test_days_with_rows_from_stored_counts_equals_factory_data_probe(source):
    """AggregatedRepository answers stored closed days from their stored row counts (read-only); the result must
    equal FactoryDB's own per-day probe for long and short periods, plant-day edges and a midnight end."""
    from factory_data.aggregates import AggregatedRepository, build_store_from_env
    from factory_data.window import TimeWindow
    store = build_store_from_env(source._parity_env)
    if store is None:
        pytest.skip("MFGAI_APP_DSN is not configured")
    today = date.today()
    t7 = time(7)
    windows = [
        TimeWindow(datetime.combine(today - timedelta(days=365), t7), datetime.combine(today, t7)),   # year
        TimeWindow(datetime.combine(today - timedelta(days=92), t7), datetime.combine(today - timedelta(days=1), t7)),
        TimeWindow(datetime.combine(today - timedelta(days=31), time()), datetime.combine(today - timedelta(days=1), time())),
        TimeWindow(datetime.combine(today - timedelta(days=14), t7), datetime.now().replace(microsecond=0)),
    ]
    for m in source.list_machines():
        agg = AggregatedRepository(source, store)
        for w in windows:
            assert agg._days_with_rows(m.machine_id, w) == source.history_days_with_rows(m.machine_id, w), \
                (m.machine_id, w)


def test_open_day_morning_equals_full_evaluation_and_its_fingerprint_is_stable(source, monkeypatch):
    """What _open_am_bundle stores for today (rows up to 07:00) equals the full-day evaluation, and once final its
    fingerprint does not move while later samples keep arriving."""
    from datetime import datetime as dt
    today, cut = date.today(), time(7)
    if dt.now() < dt.combine(today, time(8)):
        pytest.skip("run after 08:00 so this morning's rows are final")
    d0 = datetime.combine(today, time())
    checked = 0
    for m in source.list_machines()[:6]:
        fp = source.open_half_fingerprint(m.machine_id, today, cut)
        if fp is None:
            continue                                                            # machine idle since 07:15
        assert fp[1] >= d0 + timedelta(hours=7, minutes=15) and fp[0] > 0
        bounded, full = _both(source, m, [today], d0, d0 + timedelta(hours=7), monkeypatch=monkeypatch)
        assert bounded == full, m.machine_id
        assert source.open_half_fingerprint(m.machine_id, today, cut) == fp, m.machine_id
        checked += 1
    assert checked > 0


def _shift_windows(first_day, n_days):
    from factory_data.window import TimeWindow
    out = []
    for i in range(n_days):
        d0 = datetime.combine(first_day + timedelta(days=i), time())
        out += [TimeWindow(d0, d0 + timedelta(hours=7)),
                TimeWindow(d0 + timedelta(hours=7), d0 + timedelta(hours=15, minutes=30)),
                TimeWindow(d0 + timedelta(hours=15, minutes=30), d0 + timedelta(days=1)),
                TimeWindow(d0 + timedelta(hours=23), d0 + timedelta(days=1, hours=7))]
    return out


def test_segments_equal_one_evaluation_per_window(source):
    """view_day_bundles(segments=...) evaluates each day once; every window's rows must equal its own evaluation."""
    first = date.today() - timedelta(days=9)
    wins = _shift_windows(first, 4)
    for m in source.list_machines()[:4]:
        segs = [(d, f"{i}|{d}", w.start, w.end) for i, w in enumerate(wins) for d in w.days()]
        together = source.view_day_bundles(m, [], None, None, segments=segs)
        for i, w in enumerate(wins):
            alone = source.view_day_bundles(m, w.days(), w.start, w.end)
            for d in w.days():
                assert sorted(map(repr, alone[d])) == sorted(map(repr, together[f"{i}|{d}"])), (m.machine_id, w, d)


def test_days_with_rows_many_equals_one_probe_per_window(source):
    wins = _shift_windows(date.today() - timedelta(days=20), 10)
    for m in source.list_machines()[:6]:
        batch = source.history_days_with_rows_many(m.machine_id, wins)
        assert batch == [source.history_days_with_rows(m.machine_id, w) for w in wins], m.machine_id


def test_rejection_total_many_equals_one_query_per_window(source):
    wins = _shift_windows(date.today() - timedelta(days=40), 30)
    for m in source.list_machines()[:8]:
        assert source.rejection_total_many(m.machine_id, wins) == \
            [source.rejection_total(m.machine_id, w) for w in wins], m.machine_id
