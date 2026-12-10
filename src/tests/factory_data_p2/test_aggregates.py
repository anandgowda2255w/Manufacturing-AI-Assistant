"""MFGAI aggregates: window results are sums of per-view-day rows; only closed days are stored.

The per-day bundle SQL was compared with the original whole-window SQL on real HMC-2 rows (2025-03-10..12):
status, downtime-by-code, time/part count, counter diagnostics and SOP were identical.
"""
import argparse
from dataclasses import astuple
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from factory_data.aggregates import AggregatedRepository, PgAggregateStore, bundle_to_record, record_to_bundle
from factory_data.errors import SourceRangeNeedsDailyViews
from factory_data.machine_config import MachineConfig
from factory_data.window import TimeWindow

@pytest.fixture(autouse=True)
def _no_live_memo(request, monkeypatch):
    """The combining tests below call the same window repeatedly and expect live days re-read each time."""
    if request.node.name != "test_open_day_memo_is_short_and_coverage_memo_is_shared":
        monkeypatch.setattr(AggregatedRepository, "_LIVE_MEMO_TTL", -1.0)


M = MachineConfig(machine_id="_M01", machine_name="HMC", group_id=1, brand_id=1, history_type=1,
                  time_calculation_type=1, ignore_alarms=False, pwr_max=0, opr_max=0, cut_max=900,
                  dt_classification_type=0, enabled=True)


def row(kind, v=None, k1=None, k2=None, t1=None, t2=None, k3=None, k4=None, k5=None):
    return [kind, k1, k2, k3, k4, k5, None if v is None else Decimal(v), t1, t2]


def day_bundle(d, setup_first=False, setup_last=False, islands=0):
    first = ("12", "2") if setup_first else ("11", None)
    last = ("12", "2") if setup_last else ("11", None)
    base = datetime.combine(d, datetime.min.time())
    return [row("rows", 10), row("status", 6, "11"), row("status", 4, "12"), row("code12", 4, "2"),
            row("tpt", 10), row("tct", 7), row("tpcty", 3), row("d_ok", 9), row("d_neg", 1), row("d_big", 0),
            row("d_null", 0), row("sop", 3, "P1", "A", None, None, "W1", "60", "1"),
            row("alarm", 2, "71", t1=base + timedelta(hours=1), t2=base + timedelta(hours=2)),
            row("setup_isl", islands), row("first", None, *first), row("last", None, *last)]


class MemoryStore:
    """In-memory stand-in for PgAggregateStore; keeps agg_view_day records exactly as PostgreSQL would."""

    def __init__(self):
        self.days, self.shifts, self.failed = {}, {}, {}

    def get_bundles(self, mid, days, key):
        return {d: record_to_bundle(self.days[(mid, d, key)][0]) for d in days if (mid, d, key) in self.days}

    def put_bundles(self, mid, bundles, key, fingerprints=None):
        for d, b in bundles.items():
            self.days[(mid, d, key)] = (bundle_to_record(b), (fingerprints or {}).get(d, (None, None)))

    def fingerprints(self, mid, key):
        return {d: fp for (m, d, k), (_, fp) in self.days.items() if m == mid and k == key}

    def mark_failed(self, mid, days, key, error):
        for d in days:
            self.failed[(mid, d, key)] = error

    def get_shifts(self, mid, windows, key):
        return {(w.start, w.end): self.shifts[(mid, w.start, w.end, key)] for w in windows
                if (mid, w.start, w.end, key) in self.shifts}

    def put_shifts(self, mid, items, key):
        for w, rows, e in items:
            self.shifts[(mid, w.start, w.end, key)] = (rows, bool(e))


class Inner:
    def __init__(self, newest=datetime(2025, 3, 31, 12)):
        self.settings = SimpleNamespace(frequency_seconds=5, max_diff_part_count=1000)
        self.newest, self.bundle_calls, self.spec = newest, [], {}

    def latest_history_timestamp(self, mid):
        return self.newest

    def day_fingerprints(self, mid, days):
        return {d: (10, datetime.combine(d, datetime.min.time())) for d in days}

    def view_day_bundles(self, m, days, lo, hi, known_views=None, cut=None):
        self.bundle_calls.append((list(days), lo, hi) if cut is None else (list(days), lo, hi, cut))
        if cut is not None:
            return {(d, h): self.spec.get((d, h)) or self.spec.get(d) or day_bundle(d)
                    for d in days for h in ("am", "pm")}
        return {d: self.spec.get(d) or day_bundle(d) for d in days}


@pytest.fixture
def repo():
    inner = Inner()
    return AggregatedRepository(inner, MemoryStore(), on_demand_days=45), inner


def window(d0, d1):
    return TimeWindow(datetime.combine(d0, datetime.min.time()), datetime.combine(d1, datetime.min.time()))


def test_window_sums_equal_per_day_contributions_and_closed_days_are_reused(repo):
    r, inner = repo
    w = window(date(2025, 3, 1), date(2025, 3, 11))                  # 10 full days + the midnight edge day
    assert r.status_seconds(M, w, "12") == 11 * 4 * 5
    t = r.time_and_part_count(M, w)
    assert (t.tpt, t.tct, t.tot, t.tpct) == (11 * 10 * 5, 11 * 7.0, 11 * 6 * 5, 11 * 3.0)
    assert r.downtime_seconds_by_code(M, w) == {"2": 11 * 4 * 5}
    assert astuple(r.counter_diagnostics(M, w))[:6] == (110, 99, 11, 0, 0, 11 * 10 * 5)
    assert r.sop_rows(M, w)[0].tpct == 33.0
    assert r.alarm_code_counts(M, w)["71"]["count"] == 22
    calls_before = len(inner.bundle_calls)
    r.status_seconds(M, w, "11")                                    # stored: only the live edge day is read again
    assert len(inner.bundle_calls) == calls_before + 1 and inner.bundle_calls[-1][0] == [date(2025, 3, 11)]


def test_days_after_the_last_closed_day_are_never_stored(repo):
    r, inner = repo
    w = window(date(2025, 3, 29), date(2025, 4, 1))                 # newest data 2025-03-31 -> last closed 03-30
    r.status_seconds(M, w, "12")
    r.status_seconds(M, w, "12")
    recomputed = [c[0] for c in inner.bundle_calls]
    assert recomputed.count([date(2025, 3, 31), date(2025, 4, 1)]) == 2   # open days recomputed each time
    assert recomputed.count([date(2025, 3, 29), date(2025, 3, 30)]) == 1


def test_setup_episode_spanning_midnight_is_counted_once(repo):
    r, inner = repo
    d1, d2, d3 = date(2025, 3, 1), date(2025, 3, 2), date(2025, 3, 3)
    inner.spec = {d1: day_bundle(d1, setup_last=True, islands=2),
                  d2: day_bundle(d2, setup_first=True, setup_last=True, islands=1),
                  d3: day_bundle(d3, setup_first=True, islands=1)}
    assert r.setup_episode_count(M, TimeWindow(datetime(2025, 3, 1), datetime(2025, 3, 3, 23, 59, 59))) == 2


def test_unaggregated_history_beyond_the_on_demand_limit_is_unavailable_with_guidance(repo):
    r, _ = repo
    with pytest.raises(SourceRangeNeedsDailyViews) as e:
        r.status_seconds(M, window(date(2024, 1, 1), date(2025, 1, 1)), "12")
    assert "aggregate_fleet.py" in e.value.public_message and e.value.category == "DAILY_VIEWS_REQUIRED_FOR_RANGE"
    assert r.covers(M, window(date(2024, 1, 1), date(2025, 1, 1))) is False
    assert r.covers(M, window(date(2025, 3, 1), date(2025, 3, 20))) is True


def test_production_shifts_are_stored_for_closed_days(repo):
    r, inner = repo
    calls = []
    inner.production_screen_rows_batch = lambda m, shifts, known_views=None: (
        calls.append(len(shifts)) or [[{"tpct": Decimal(1), "duration": timedelta(minutes=5)}] for _ in shifts])
    inner.history_rows_exist_many = lambda mid, ws: [True] * len(ws)
    s = [{"window": TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 2, 15)), "shift_end": datetime(2025, 3, 2, 15)}]
    first = r.production_screen_rows_batch(M, s)
    again = r.production_screen_rows_batch(M, s)
    assert calls == [1] and first == again
    assert r.history_rows_exist_many("_M01", [s[0]["window"]]) == [True]


def test_non_type1_machines_are_delegated_unchanged(repo):
    r, inner = repo
    other = MachineConfig(**{**M.__dict__, "time_calculation_type": 2})
    inner.time_and_part_count = lambda m, w: "inner"
    assert r.time_and_part_count(other, window(date(2025, 3, 1), date(2025, 3, 2))) == "inner"


def test_long_alarm_windows_are_summarised_per_code_with_the_same_counting_rule(repo):
    from factory_data import alarms
    r, inner = repo
    inner.get_machine = lambda mid: M
    inner.machine_history_rows_exist = lambda m, w: True
    inner.alarm_settings = lambda brand: [SimpleNamespace(code="71", description="Door open", ignore=False)]
    res = alarms.get_alarm_history(r, "_M01", window(date(2025, 3, 1), date(2025, 4, 5)))
    assert res.status.value == "SUCCESS", res.message
    d = res.data
    assert d["alarm_count"] == 36 * 2 and d["records_listed"] is False and d["episodes"] == []
    assert d["by_code"][0]["alarm_code"] == "71" and d["by_code"][0]["duration_seconds"] == 72 * 5


def test_bundle_rows_survive_the_mfgai_app_record_round_trip_exactly():
    d = date(2025, 3, 11)
    b = day_bundle(d, setup_first=True, islands=3) + [row("status", 2, None), row("code12", 1, None)]
    norm = lambda rows: sorted((tuple("" if x is None else x for x in r[:6]), r[6] or Decimal(0), r[7] or "", r[8] or "")
                               for r in rows)
    assert norm(record_to_bundle(bundle_to_record(b))) == norm(b)
    assert record_to_bundle(bundle_to_record([])) == []             # an empty view day stays empty


def test_pg_store_sql_contract_upserts_and_reads_only_complete_rows():
    executed = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): executed.append((sql, params))
        def executemany(self, sql, rows): executed.append((sql, list(rows)))
        def fetchall(self): return []
        def fetchone(self): return (7,)

    class Conn:
        closed = 0
        def cursor(self): return Cur()
        def commit(self): executed.append(("COMMIT", None))
        def rollback(self): pass

    st = PgAggregateStore(lambda: Conn())
    d = date(2025, 3, 11)
    st.put_bundles("_M01", {d: day_bundle(d)}, "k", fingerprints={d: (10, datetime(2025, 3, 11, 23))})
    sql, rows = executed[0]
    assert "mfgai_app.agg_view_day" in sql and "ON CONFLICT (machine_id, view_day, calc_key) DO UPDATE" in sql
    assert sql.count("%s") == len(rows[0]) and rows[0][3] == "complete" and rows[0][4] == 10
    st.get_bundles("_M01", [d], "k")
    assert "state = 'complete'" in executed[-2][0]
    st.mark_failed("_M01", [d], "k", "boom")
    assert "WHERE mfgai_app.agg_view_day.state = 'failed'" in executed[-2][0]   # never overwrites a complete day
    assert st.start_run("backfill") == 7


def _fleet(machines, failing=(), no_history=()):
    import scripts.aggregate_fleet as job
    inner = Inner(newest=datetime(2025, 3, 10, 12))
    inner.machine_history_bounds = lambda mid: ({"status": "NO_ROWS"} if mid in no_history else
                                                {"status": "OK", "min": datetime(2025, 3, 1), "max": inner.newest})
    inner.production_screen_rows_batch = lambda m, specs, known_views=None: [[{"tpct": 1}] for _ in specs]
    inner.history_rows_exist_many = lambda mid, ws: [True] * len(ws)
    real = inner.view_day_bundles

    def bundles(m, days, lo, hi, known_views=None, cut=None):
        if m.machine_id in failing:
            raise RuntimeError("synthetic failure")
        return real(m, days, lo, hi, cut=cut)
    inner.view_day_bundles = bundles
    store = MemoryStore()
    repo = AggregatedRepository(inner, store, on_demand_days=10 ** 9)
    args = argparse.Namespace(mode="backfill", start=None, end=None, recheck_days=7, verify_all=False,
                              skip_shifts=False, skip_halves=True, halves_only=False)

    def one_shift(day):
        base = datetime.combine(day, datetime.min.time())
        w = TimeWindow(base + timedelta(hours=7), base + timedelta(hours=15))
        return [SimpleNamespace(shift_id=1, start=w.start, end=w.end, name="A", window=lambda w=w: w)]
    job.resolve_shift_windows = lambda defs, day: one_shift(day)
    results = {mid: job.aggregate_machine(repo, store, MachineConfig(**{**M.__dict__, "machine_id": mid}),
                                          [], args, lambda s: None) for mid in machines}
    return repo, store, inner, results, args


def test_fleet_backfill_covers_every_machine_isolates_failures_and_reports_missing_history():
    _, store, _, res, _ = _fleet(["_M01", "_M02", "_M03"], failing={"_M02"}, no_history={"_M03"})
    assert res["_M01"][:2] == (9, 9)                               # 2025-03-01..09 closed days, one shift each
    assert res["_M02"][0] == 0 and len([k for k in store.failed if k[0] == "_M02"]) == 9  # recorded, run continues
    assert res["_M03"] == (0, 0, "no recorded history")


def test_rerun_resumes_without_duplicates_and_late_rows_trigger_recompute():
    import scripts.aggregate_fleet as job
    repo, store, inner, _, args = _fleet(["_M01"])
    m = MachineConfig(**{**M.__dict__, "machine_id": "_M01"})
    before = (len(store.days), len(store.shifts))
    assert job.aggregate_machine(repo, store, m, [], args, lambda s: None)[:2] == (0, 0)
    assert (len(store.days), len(store.shifts)) == before          # nothing recomputed or duplicated
    late = date(2025, 3, 4)
    inner.day_fingerprints = lambda mid, days: {d: (11 if d == late else 10, datetime.combine(d, datetime.min.time()))
                                                for d in days}
    args.mode, args.verify_all = "incremental", True
    days, shifts, _ = job.aggregate_machine(repo, store, m, [], args, lambda s: None)
    assert days == 1                                               # only the day with a late row
    assert shifts == 7                                             # 03-03 .. 03-09: previous day + 5-day look-back


def test_open_day_memo_is_short_and_coverage_memo_is_shared(monkeypatch):
    """One question asks several metrics for the same window: the open day and the coverage check are computed
    once within their memo lifetime (15 s / 120 s), then recomputed (2026-11-05 fleet-comparison timing)."""
    import factory_data.aggregates as agg
    clock = [1000.0]
    monkeypatch.setattr(agg.time, "time", lambda: clock[0])
    monkeypatch.setattr(AggregatedRepository, "_LIVE_MEMO_TTL", 15.0)
    inner = Inner()
    inner.history_days_with_rows = lambda mid, w, _calls=[]: _calls.append(1) or [date(2025, 3, 31)]
    r = AggregatedRepository(inner, MemoryStore())
    w = TimeWindow(datetime(2025, 3, 31), datetime(2025, 4, 1, 12))
    r.status_seconds(M, w, "12")
    r.status_seconds(M, w, "13")
    live_calls = [c for c in inner.bundle_calls if date(2025, 4, 1) in c[0]]
    assert len(live_calls) == 1                         # second metric reused the open-day evaluation
    clock[0] += 16
    r.status_seconds(M, w, "12")
    assert len([c for c in inner.bundle_calls if date(2025, 4, 1) in c[0]]) == 2   # stale after 15 s
    r.history_days_with_rows("_M01", w)
    r.history_days_with_rows("_M01", w)
    assert inner.history_days_with_rows.__defaults__[0] == [1]


# -- freshness: late or back-filled FactoryDB rows ---------------------------------------------------
def _clear_memo(r):
    """A later request, after the memo lifetime: request memo and per-day fingerprint cache both expired."""
    r.__dict__.get("_memo_store", {}).clear()
    r.__dict__.get("_fp_cache", {}).clear()


def test_stored_day_is_recomputed_when_its_raw_history_changed(repo):
    r, inner = repo
    w = window(date(2025, 3, 1), date(2025, 3, 3))
    r.status_seconds(M, w, "12")
    calls = len(inner.bundle_calls)
    _clear_memo(r)
    r.status_seconds(M, w, "12")                                  # unchanged fingerprints: stored days reused
    assert [c[0] for c in inner.bundle_calls[calls:]] == [[date(2025, 3, 3)]]   # only the live edge day
    changed = date(2025, 3, 2)
    base = inner.day_fingerprints
    inner.day_fingerprints = lambda mid, days: {d: ((99, fp[1]) if d == changed else fp)
                                                for d, fp in base(mid, days).items()}
    _clear_memo(r)
    calls = len(inner.bundle_calls)
    r.status_seconds(M, w, "12")
    assert [date(2025, 3, 2)] in [c[0] for c in inner.bundle_calls[calls:]]


def test_long_windows_recheck_only_days_stored_empty(repo, monkeypatch):
    r, inner = repo
    monkeypatch.setenv("MFGAI_AGG_VERIFY_DAYS", "1")
    days = [date(2025, 3, 1), date(2025, 3, 2), date(2025, 3, 3)]
    r._store.put_bundles("_M01", {d: day_bundle(d) for d in days}, r._bundle_key(M),
                         fingerprints={days[0]: (0, None), days[1]: (10, datetime(2025, 3, 2)),
                                       days[2]: (10, datetime(2025, 3, 3))})
    probed = []
    inner.day_fingerprints = lambda mid, ds: probed.extend(ds) or {d: (500, datetime(2025, 3, 1, 23)) for d in ds}
    assert r.stale_days("_M01", r._bundle_key(M), days) == {days[0]}
    assert probed == [days[0]]                                    # filled-in empty day only, not the whole window


def test_shift_stored_without_history_is_recomputed_once_history_exists(repo):
    r, inner = repo
    calls, exists = [], {"now": False}
    inner.production_screen_rows_batch = lambda m, shifts, known_views=None: (
        calls.append(len(shifts)) or [[{"tpct": Decimal(7)}] if exists["now"] else [] for _ in shifts])
    inner.history_rows_exist_many = lambda mid, ws: [exists["now"]] * len(ws)
    s = [{"window": TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 2, 15)), "shift_end": datetime(2025, 3, 2, 15)}]
    assert r.production_screen_rows_batch(M, s) == [[]]
    _clear_memo(r)
    assert r.production_screen_rows_batch(M, s) == [[]] and calls == [1]       # still no history: cache reused
    exists["now"] = True                                                        # data back-filled later
    _clear_memo(r)
    assert r.production_screen_rows_batch(M, s) == [[{"tpct": Decimal(7)}]] and calls == [1, 1]
    assert r.history_rows_exist_many("_M01", [s[0]["window"]]) == [True]


def test_shift_is_recomputed_when_a_day_in_its_counter_lookback_changed(repo):
    r, inner = repo
    key = r._bundle_key(M)
    d = date(2025, 3, 10)
    span = [d - timedelta(days=n) for n in range(0, 7)] + [d + timedelta(days=1)]
    r._store.put_bundles("_M01", {x: day_bundle(x) for x in span}, key,
                         fingerprints={x: (10, datetime.combine(x, datetime.min.time())) for x in span})
    calls = []
    inner.production_screen_rows_batch = lambda m, shifts, known_views=None: (
        calls.append(len(shifts)) or [[{"tpct": Decimal(1)}] for _ in shifts])
    inner.history_rows_exist_many = lambda mid, ws: [True] * len(ws)
    s = [{"window": TimeWindow(datetime(2025, 3, 10, 7), datetime(2025, 3, 10, 15)), "shift_end": datetime(2025, 3, 10, 15)}]
    r.production_screen_rows_batch(M, s)
    _clear_memo(r)
    r.production_screen_rows_batch(M, s)
    assert calls == [1]
    base = inner.day_fingerprints
    inner.day_fingerprints = lambda mid, ds: {x: ((11, fp[1]) if x == date(2025, 3, 6) else fp)
                                              for x, fp in base(mid, ds).items()}       # 4 days earlier
    _clear_memo(r)
    r.production_screen_rows_batch(M, s)
    assert calls == [1, 1]


# -- plant-day half-day bundles (windows starting/ending at the plant day start, e.g. 07:00) ----------
def test_plant_day_window_reads_edge_days_from_stored_halves(repo):
    r, inner = repo
    w = TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 9, 7))      # 'last week' as plant days
    assert r.status_seconds(M, w, "12") == 8 * 4 * 5                      # 6 whole days + 2 half days
    half_calls = [c for c in inner.bundle_calls if len(c) == 4]
    assert half_calls == [([date(2025, 3, 2), date(2025, 3, 9)], datetime(2025, 3, 2), datetime(2025, 3, 10),
                           datetime(2025, 3, 2, 7).time())]               # both edges in one statement
    assert not [c for c in inner.bundle_calls if len(c) == 3 and date(2025, 3, 2) in c[0]]   # never read live
    calls = len(inner.bundle_calls)
    _clear_memo(r)
    assert r.status_seconds(M, w, "12") == 8 * 4 * 5
    assert len(inner.bundle_calls) == calls                               # everything served from mfgai_app


def test_half_day_uses_its_own_half_and_setup_islands_merge_at_the_cut(repo):
    r, inner = repo
    d1, d2 = date(2025, 3, 2), date(2025, 3, 3)
    inner.spec = {(d1, "pm"): day_bundle(d1, setup_last=True, islands=1),
                  (d1, "am"): [row("rows", 99), row("status", 99, "12")],  # before 07:00: must not be used
                  (d2, "am"): day_bundle(d2, setup_first=True, islands=1)}
    w = TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 3, 7))
    assert r.status_seconds(M, w, "12") == 2 * 4 * 5
    assert r.setup_episode_count(M, w) == 1                               # one island across midnight


def test_stored_half_is_recomputed_when_its_raw_day_changed(repo):
    r, inner = repo
    w = TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 5, 7))
    r.status_seconds(M, w, "12")
    base = inner.day_fingerprints
    inner.day_fingerprints = lambda mid, days: {d: ((77, fp[1]) if d == date(2025, 3, 5) else fp)
                                                for d, fp in base(mid, days).items()}
    _clear_memo(r)
    calls = len(inner.bundle_calls)
    r.status_seconds(M, w, "12")
    assert [c[0] for c in inner.bundle_calls[calls:] if len(c) == 4] == [[date(2025, 3, 5)]]


def test_windows_inside_one_day_or_on_open_days_stay_live(repo):
    r, inner = repo
    r.status_seconds(M, TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 2, 15)), "12")   # one shift
    r.status_seconds(M, TimeWindow(datetime(2025, 3, 30, 7), datetime(2025, 4, 1, 7)), "12")   # ends on open day
    assert [c[0] for c in inner.bundle_calls if len(c) == 4] == [[date(2025, 3, 30)]]          # only the closed edge
    assert [date(2025, 3, 2)] in [c[0] for c in inner.bundle_calls if len(c) == 3]
    assert not any(k[2].endswith("@150000") for k in r._store.days)


def test_fleet_job_fills_both_halves_at_the_plant_day_start_and_resumes():
    import scripts.aggregate_fleet as job
    repo, store, inner, _, args = _fleet(["_M01"])
    m = MachineConfig(**{**M.__dict__, "machine_id": "_M01"})
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(9)]
    assert job.aggregate_halves(repo, store, m, [], args, days, set(), {}, lambda s: None) == 9
    cut = datetime(2025, 3, 1, 7).time()
    for half in ("am", "pm"):
        assert set(store.fingerprints("_M01", repo._half_key(m, half, cut))) == set(days)
    assert job.aggregate_halves(repo, store, m, [], args, days, set(), {}, lambda s: None) == 0   # resumable
    args.mode = "incremental"                                             # incremental: recent missing only
    store.days = {k: v for k, v in store.days.items() if "@" not in k[2]}
    assert job.aggregate_halves(repo, store, m, [], args, days, set(), {}, lambda s: None) == 9  # within 62 days


# -- long periods: shared fingerprints, memoized coverage checks, parallel per-machine prefetch ---------
def _stored_plant_week(r):
    w = TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 9, 7))
    r.status_seconds(M, w, "12")                                          # store 6 whole days + 2 halves
    _clear_memo(r)
    return w


def test_whole_days_and_halves_share_one_fingerprint_query(repo):
    r, inner = repo
    w = _stored_plant_week(r)
    asked = []
    base = inner.day_fingerprints
    inner.day_fingerprints = lambda mid, days: asked.append(sorted(days)) or base(mid, days)
    r.warm_fingerprints(M, w)
    r.status_seconds(M, w, "12")
    r.downtime_seconds_by_code(M, w)
    assert asked == [[date(2025, 3, 2) + timedelta(days=n) for n in range(8)]]   # one query, all 8 days


def test_coverage_checks_are_asked_once_per_request():
    inner = Inner()
    calls = []
    inner.existing_views = lambda mid, days: calls.append("views") or list(days)
    inner.history_rows_exist = lambda mid, w: calls.append("rows") or True
    r = AggregatedRepository(inner, MemoryStore())
    w = window(date(2025, 3, 1), date(2025, 3, 8))
    for _ in range(3):                                                    # e.g. OEE, downtime, rejection
        r.existing_views("_M01", w.days())
        r.history_rows_exist("_M01", w)
    assert calls == ["views", "rows"]


class _ConnInner(Inner):
    """Inner repository that, like PostgresRepository, can open worker connections."""
    opened = []

    def __init__(self, conn=None, settings=None, connect=None, plant_timezone=None, settings_refresh_seconds=None):
        super().__init__()
        self._conn = SimpleNamespace(close=lambda: None)
        self._connect = (lambda: object()) if conn is None else None
        _ConnInner.opened.append(conn is not None)
        self.machines = {mid: MachineConfig(**{**M.__dict__, "machine_id": mid}) for mid in ("_M01", "_M02", "_M03")}

    def get_machine(self, mid):
        return self.machines.get(mid)

    def existing_views(self, mid, days):
        return []

    def history_rows_exist(self, mid, w):
        return True

    def history_days_with_rows(self, mid, w):
        return list(w.days())


def test_prefetch_checks_runs_per_machine_checks_in_workers_and_main_path_reuses_them(monkeypatch):
    monkeypatch.setattr(AggregatedRepository, "_LIVE_MEMO_TTL", 15.0)
    _ConnInner.opened = []
    main_inner = _ConnInner()
    r = AggregatedRepository(main_inner, MemoryStore())
    w = TimeWindow(datetime(2025, 3, 2, 7), datetime(2025, 3, 9, 7))
    pairs = [(mid, w) for mid in ("_M01", "_M02", "_M03")]
    assert r.prefetch_checks(pairs, workers=3) > 0
    assert _ConnInner.opened.count(True) == 3                             # one worker connection each
    main_inner.view_day_bundles = lambda *a, **k: pytest.fail("main path re-read FactoryDB")
    main_inner.day_fingerprints = lambda *a, **k: pytest.fail("main path re-fingerprinted")
    main_inner.existing_views = lambda *a, **k: pytest.fail("main path re-checked views")
    for mid in ("_M01", "_M02", "_M03"):
        m = main_inner.get_machine(mid)
        assert r.status_seconds(m, w, "12") == 8 * 4 * 5
        r.existing_views(mid, w.days())
        r.history_rows_exist(mid, w)
