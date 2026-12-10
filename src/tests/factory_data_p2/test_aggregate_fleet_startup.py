"""Scheduled aggregation job (2026-11-16): waits for the databases after boot, and keeps the full re-check of
every stored day to a weekly night run instead of every nightly catch-up."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone

import pytest

from factory_data.errors import SourceAuthenticationFailed, SourceQueryFailed

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "aggregate_fleet.py")
_spec = importlib.util.spec_from_file_location("aggregate_fleet_startup_under_test", _PATH)
fleet = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fleet)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_database_not_ready_is_retried_until_it_answers():
    clock, calls, logged = _Clock(), [], []

    def action():
        calls.append(clock.now)
        if len(calls) < 3:
            raise SourceQueryFailed("A FactoryDB database query failed.")
        return "repo"

    assert fleet.when_ready(action, 300, log=logged.append, sleep=clock.sleep, clock=clock) == "repo"
    assert calls == [0, 15, 30] and len(logged) == 2 and "retrying in 15 s" in logged[0]


def test_retrying_stops_after_the_wait_limit():
    clock = _Clock()

    def action():
        raise SourceQueryFailed("A FactoryDB database query failed.")

    with pytest.raises(SourceQueryFailed):
        fleet.when_ready(action, 60, log=lambda s: None, sleep=clock.sleep, clock=clock)
    assert clock.now <= 60


def test_sign_in_errors_are_not_retried():
    clock, calls = _Clock(), []

    def action():
        calls.append(1)
        raise SourceAuthenticationFailed("bad password")

    with pytest.raises(SourceAuthenticationFailed):
        fleet.when_ready(action, 300, log=lambda s: None, sleep=clock.sleep, clock=clock)
    assert calls == [1] and clock.now == 0


IST = timezone(timedelta(hours=5, minutes=30))
NIGHT = datetime(2026, 11, 17, 2, 0, tzinfo=IST)
MORNING = datetime(2026, 11, 16, 8, 18, tzinfo=IST)


@pytest.mark.parametrize("last_full,now,every,due", [
    (None, NIGHT, 7, True),                                   # never fully checked: do it tonight
    (NIGHT - timedelta(days=8), NIGHT, 7, True),              # a week old: due
    (NIGHT - timedelta(days=3), NIGHT, 7, False),             # checked this week: recent days only
    (None, MORNING, 7, False),                                # catch-up after boot in the day: never the full check
    (None, NIGHT, 0, False),                                  # option off
])
def test_full_check_only_weekly_and_only_at_night(last_full, now, every, due):
    assert fleet.full_verify_due(last_full, now, every) is due


def test_nightly_task_no_longer_rechecks_every_day_on_every_run():
    cmd = open(os.path.join(os.path.dirname(_PATH), "run_aggregation.cmd"), encoding="utf-8").read()
    nightly = next(line for line in cmd.splitlines() if "aggregate_fleet.py" in line and "62" in line)
    assert "--verify-all-every-days 7" in nightly and "--verify-all " not in nightly
