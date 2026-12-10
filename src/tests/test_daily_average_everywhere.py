"""A multi-day OEE is FactoryDB's 'Average OEE' (plain mean of daily values) in every answer, not only the single-machine
one: ranking, comparison, trend and plant tables use analytics/engine/daily_oee.py (1 Dec 2026: CY-52 showed 45.98%
in its own answer and 42.09% in a ranking of the same period)."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from factory_data.results import Result
from factory_data.window import TimeWindow
from analytics.engine import daily_oee

DAY1, DAY2 = datetime(2026, 11, 30, 7), datetime(2026, 12, 1, 7)
_DAILY = {DAY1: {"oee_pct": 41.31, "availability_pct": 70.0, "performance_pct": 70.0, "quality_pct": 84.0},
          DAY2: {"oee_pct": 50.64, "availability_pct": 74.0, "performance_pct": 70.6, "quality_pct": 97.0}}


def _days(svc, s, e):
    return [(d.date(), TimeWindow(d, d + timedelta(days=1))) for d in (DAY1 - timedelta(days=1), DAY1, DAY2)]


def _svc():
    return SimpleNamespace(oee=lambda ids, w: Result.success(dict(_DAILY[w.start])) if w.start in _DAILY
                           else Result.no_data("none"), repo=None)


def test_a_table_gets_each_machines_daily_average_and_keeps_the_pooled_value():
    values = {"CY52": {"oee": 42.09, "availability": 71.77, "performance": 70.42, "quality": 83.27, "utilization": 50.0}}
    with patch("analytics.engine.daily_oee._day_windows", side_effect=_days):
        basis = daily_oee.apply_to_table(_svc(), values, TimeWindow(DAY1, DAY2 + timedelta(days=1)))
    assert basis == "daily_average"
    assert values["CY52"]["oee"] == 45.98 and values["CY52"]["quality"] == 90.5
    assert values["CY52"]["utilization"] == 50.0                 # utilisation is not averaged, as in FactoryDB's banner
    assert values["CY52"]["_pooled_oee"]["oee"] == 42.09


def test_a_single_day_is_unchanged():
    values = {"CY52": {"oee": 41.31}}
    with patch("analytics.engine.daily_oee._day_windows", side_effect=_days):
        assert daily_oee.apply_to_table(_svc(), values, TimeWindow(DAY1, DAY1 + timedelta(days=1))) is None
    assert values["CY52"]["oee"] == 41.31


def test_a_long_period_stays_pooled_and_says_so(monkeypatch):
    monkeypatch.setenv("MFGAI_MAX_SHIFT_ANALYTICS_DAYS", "1")
    values = {"CY52": {"oee": 42.09}}
    w = TimeWindow(DAY1, DAY2 + timedelta(days=1))
    with patch("analytics.engine.daily_oee._day_windows", side_effect=_days):
        basis = daily_oee.apply_to_table(_svc(), values, w)
        note = daily_oee.basis_note(basis, w, _svc())
    assert basis == "pooled_long_period" and values["CY52"]["oee"] == 42.09
    assert "pooled over the whole period" in note


def test_the_note_names_the_daily_average():
    assert "FactoryDB's 'Average OEE'" in daily_oee.basis_note("daily_average")
    assert daily_oee.basis_note(None) is None
