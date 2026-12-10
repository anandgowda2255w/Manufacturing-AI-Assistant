"""The open day read up to a time of day (a period ending at today's plant day start) is stored once final and reused
while its source fingerprint is unchanged; late rows or a not-yet-final morning are evaluated live."""
from datetime import date, datetime, time

import pytest

from factory_data.aggregates import AggregatedRepository
from tests.factory_data_p2.test_aggregates import M, Inner, MemoryStore

OPEN = date(2025, 3, 31)                                    # Inner's newest sample is 2025-03-31 12:00
CUT = time(7)
W = __import__("factory_data.window", fromlist=["TimeWindow"]).TimeWindow(datetime(2025, 3, 30, 7), datetime(2025, 3, 31, 7))


class OpenInner(Inner):
    def __init__(self):
        super().__init__()
        self.fp = (50, datetime(2025, 3, 31, 7, 15, 5))

    def open_half_fingerprint(self, mid, d, cut):
        assert (d, cut) == (OPEN, CUT)
        return self.fp


@pytest.fixture
def repo(monkeypatch):
    monkeypatch.setattr(AggregatedRepository, "_LIVE_MEMO_TTL", -1.0)   # every call re-checks, as after 15 s
    inner, store = OpenInner(), MemoryStore()
    return AggregatedRepository(inner, store, on_demand_days=45), inner, store


def open_calls(inner):
    return [c for c in inner.bundle_calls if c[0] == [OPEN]]


def test_final_open_morning_is_evaluated_once_then_read_from_the_store(repo):
    r, inner, store = repo
    first = r.status_seconds(M, W, "12")
    assert open_calls(inner) == [([OPEN], datetime(2025, 3, 31), datetime(2025, 3, 31, 7))]
    assert store.fingerprints(M.machine_id, r._open_key(M, CUT)) == {OPEN: inner.fp}
    assert r.status_seconds(M, W, "12") == first
    assert len(open_calls(inner)) == 1                       # reused, not evaluated again
    assert r._live_days(M, W) == []                          # so the fleet prefetch no longer evaluates it live


def test_late_rows_change_the_fingerprint_and_the_morning_is_recomputed(repo):
    r, inner, store = repo
    r.status_seconds(M, W, "12")
    inner.fp = (51, inner.fp[1])                             # a late row written into the morning
    r.status_seconds(M, W, "12")
    assert len(open_calls(inner)) == 2
    assert store.fingerprints(M.machine_id, r._open_key(M, CUT)) == {OPEN: (51, inner.fp[1])}


def test_morning_that_is_not_final_yet_is_evaluated_live_and_not_stored(repo):
    r, inner, store = repo
    inner.fp = None                                          # no sample after 07:15 yet
    r.status_seconds(M, W, "12")
    r.status_seconds(M, W, "12")
    assert len(open_calls(inner)) == 2
    assert store.fingerprints(M.machine_id, r._open_key(M, CUT)) == {}


def test_store_failure_falls_back_to_live_evaluation(repo, monkeypatch):
    r, inner, store = repo
    open_key = r._open_key(M, CUT)

    def broken(real):
        def call(mid, *a, **k):
            if open_key in a or k.get("key") == open_key:
                raise RuntimeError("mfgai_app unavailable")
            return real(mid, *a, **k)
        return call
    monkeypatch.setattr(store, "fingerprints", broken(store.fingerprints))
    monkeypatch.setattr(store, "put_bundles", broken(store.put_bundles))
    assert r.status_seconds(M, W, "12") == r.status_seconds(M, W, "12")
    assert len(open_calls(inner)) == 2


def test_closed_days_and_other_windows_are_unchanged(repo):
    r, inner, _ = repo
    full, halves, live = r._split_days(M, W)
    assert full == [] and halves == {date(2025, 3, 30): ("pm", CUT), OPEN: ("am", CUT)} and live == []
    # a window starting inside the open day (e.g. 'today') stays live
    from factory_data.window import TimeWindow
    assert r._split_days(M, TimeWindow(datetime(2025, 3, 31, 7), datetime(2025, 3, 31, 12)))[2] == [OPEN]
    # the whole open day and the days after it stay live
    assert r._split_days(M, TimeWindow(datetime(2025, 3, 31), datetime(2025, 4, 1, 7)))[2] == [OPEN, date(2025, 4, 1)]


def test_job_stores_the_final_open_morning(repo):
    r, inner, store = repo
    assert r.store_open_halves(M, CUT) == "2025-03-31 up to 07:00 stored"
    assert OPEN in store.fingerprints(M.machine_id, r._open_key(M, CUT))
    inner.fp = None
    assert r.store_open_halves(M, CUT) == "2025-03-31 up to 07:00 not final yet"


def test_days_with_rows_answers_stored_days_from_counts_and_probes_only_the_rest(monkeypatch):
    """history_days_with_rows: stored closed full days come from their stored row counts; only the other days are
    probed in FactoryDB, with the same per-day bounds (a window ending at midnight probes that midnight point)."""
    from datetime import timedelta
    from factory_data.window import TimeWindow

    class ProbeInner(OpenInner):
        def __init__(self):
            super().__init__()
            self.probes = []

        def get_machine(self, mid):
            return M

        def history_days_with_rows(self, mid, w):
            self.probes.append((w.start, w.end))
            return [d for d in w.days() if d != date(2025, 3, 5)]     # every probed day has rows except 03-05

    monkeypatch.setattr(AggregatedRepository, "_LIVE_MEMO_TTL", -1.0)
    inner, store = ProbeInner(), MemoryStore()
    r = AggregatedRepository(inner, store, on_demand_days=45)
    stored = [date(2025, 3, 1) + timedelta(days=i) for i in range(10)]          # 03-01 .. 03-10
    for d in stored:
        store.put_bundles(M.machine_id, {d: []}, r._bundle_key(M),
                          fingerprints={d: inner.day_fingerprints(M.machine_id, [d])[d] if d != date(2025, 3, 3)
                                        else (0, None)})
    inner.day_fingerprints = lambda mid, days: {d: ((0, None) if d == date(2025, 3, 3) else
                                                    (10, datetime.combine(d, datetime.min.time()))) for d in days}
    w = TimeWindow(datetime(2025, 2, 28, 7), datetime(2025, 3, 12))
    got = r.history_days_with_rows(M.machine_id, w)
    # 03-03 stored empty -> no rows; 03-01..03-10 others from counts; 02-28 edge, 03-11 unstored, 03-12 midnight probed
    assert date(2025, 3, 3) not in got and date(2025, 3, 2) in got
    assert {date(2025, 2, 28), date(2025, 3, 11), date(2025, 3, 12)} <= set(got)
    assert inner.probes == [(datetime(2025, 2, 28, 7), datetime(2025, 3, 1)),
                            (datetime(2025, 3, 11), datetime(2025, 3, 12))]
