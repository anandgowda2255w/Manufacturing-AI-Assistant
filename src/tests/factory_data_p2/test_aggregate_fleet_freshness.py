"""Scheduled aggregation job: back-filled data in old empty dates is picked up automatically (2026-11-11)."""
import argparse
import importlib.util
import os
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from factory_data.window import TimeWindow

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "aggregate_fleet.py")
_spec = importlib.util.spec_from_file_location("aggregate_fleet_under_test", _PATH)
fleet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fleet)

FIRST, LAST = date(2025, 1, 1), date(2025, 3, 31)   # 90 closed days; recheck window = last 7 days


class Store:
    def __init__(self, fingerprints, shifts):
        self.fp, self.shifts, self.put = fingerprints, shifts, []
        self.locked, self.marked, self.runs = False, 0, []

    def fingerprints(self, mid, key):
        return dict(self.fp)

    def get_shifts(self, mid, windows, key):
        return {(w.start, w.end): self.shifts[(w.start, w.end)] for w in windows if (w.start, w.end) in self.shifts}

    def put_shifts(self, mid, items, key):
        self.put.extend(w.start.date() for w, _, _ in items)

    def mark_failed(self, *a):
        raise AssertionError("no failures expected")

    def try_job_lock(self):
        return not self.locked

    def abandon_dead_runs(self):
        return self.marked

    def start_run(self, mode):
        self.runs.append(mode)
        return 1

    def finish_run(self, *a):
        pass


def _shift(d):
    return TimeWindow(datetime.combine(d, datetime.min.time()) + timedelta(hours=7),
                      datetime.combine(d, datetime.min.time()) + timedelta(hours=15))


def _repo(current_fp, history_days, computed):
    inner = SimpleNamespace(
        production_screen_rows_batch=lambda m, specs, known_views=None: [[] for _ in specs],
        history_rows_exist_many=lambda mid, ws: [w.start.date() in history_days for w in ws])
    return SimpleNamespace(
        _eligible=lambda m: True, _inner=inner,
        machine_history_bounds=lambda mid: {"status": "OK", "min": datetime.combine(FIRST, datetime.min.time())},
        _last_closed_day=lambda mid: LAST, _bundle_key=lambda m: "k", _shift_key=lambda: "s",
        day_fingerprints=lambda mid, days: {d: current_fp(d) for d in days},
        compute_days=lambda m, days, key: computed.extend(days))


@pytest.fixture(autouse=True)
def _one_shift_per_day(monkeypatch):
    monkeypatch.setattr(fleet, "resolve_shift_windows", lambda defs, d: [d])
    monkeypatch.setattr(fleet.production_screen, "shift_specs",
                        lambda day_windows: [((d, 1, None), {"window": _shift(d)}) for d, _ in day_windows])
    monkeypatch.setattr(fleet.production_screen, "BATCH_DAYS", 30)


def _args(**kw):
    base = dict(mode="incremental", start=None, end=None, recheck_days=7, verify_all=False, skip_shifts=False,
                skip_halves=True, halves_only=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_hourly_run_recomputes_an_old_empty_day_that_was_back_filled():
    all_days = [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]
    filled = date(2025, 1, 15)                                          # far outside the 7-day recheck window
    stored = {d: ((0, None) if d == filled else (10, datetime.combine(d, datetime.min.time()))) for d in all_days}
    shifts = {(_shift(d).start, _shift(d).end): ([], d != filled) for d in all_days}
    store, computed = Store(stored, shifts), []
    current = lambda d: (500, datetime.combine(d, datetime.min.time())) if d == filled else stored[d]
    repo = _repo(current, history_days=set(all_days), computed=computed)
    days, n_shifts, status = fleet.aggregate_machine(repo, store, SimpleNamespace(machine_id="_M01"), [1], _args(),
                                                     lambda s: None)
    assert status == "ok" and computed == [filled]
    # the filled day's shift, plus the shifts whose counter look-back includes it
    assert filled in store.put and set(store.put) <= {filled + timedelta(days=k) for k in range(-1, 7)}


def test_shift_stored_without_history_is_recomputed_when_history_appears_even_if_day_unchanged():
    all_days = [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]
    stored = {d: (10, datetime.combine(d, datetime.min.time())) for d in all_days}
    gap = date(2025, 2, 1)
    shifts = {(_shift(d).start, _shift(d).end): ([], d != gap) for d in all_days}
    store, computed = Store(stored, shifts), []
    repo = _repo(lambda d: stored[d], history_days=set(all_days), computed=computed)
    fleet.aggregate_machine(repo, store, SimpleNamespace(machine_id="_M01"), [1], _args(), lambda s: None)
    assert computed == [] and store.put == [gap]


def test_only_one_run_at_a_time_and_dead_runs_are_closed(monkeypatch):
    store = Store({}, {})
    monkeypatch.setattr(fleet, "build_store_from_env", lambda: store)
    monkeypatch.setattr(fleet, "build_repository_from_env", lambda: SimpleNamespace(
        shift_rows=lambda: [], list_machines=lambda: []))
    monkeypatch.setattr(fleet, "AggregatedRepository", lambda inner, st, on_demand_days: inner)
    monkeypatch.setattr(fleet, "shifts_from_rows", lambda rows: [])
    monkeypatch.setattr(fleet, "load_dotenv", lambda *a, **k: None)
    store.locked = True
    assert fleet.main([]) == 0 and store.runs == []                    # another run holds the lock: exit quietly
    store.locked, store.marked = False, 2
    assert fleet.main([]) == 0 and store.runs == ["incremental"]
