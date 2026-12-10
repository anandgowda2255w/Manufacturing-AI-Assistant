"""A whole-month utilization follows FactoryDB's Monthly Utilization report, which also counts the first production day
of the next month (MonthlyUtilController loops `date <= startDateMonth.AddMonths(1)`)."""
import datetime as dt
from types import SimpleNamespace

import pytest

from analytics.engine import oee as engine
from factory_data.results import Status
from factory_data.window import TimeWindow
from llm import answer_builder as ab

CALENDAR = {"utilisation_pct": 28.47, "effective_utilisation_pct": 15.27, "capacity_utilisation_pct": 59.22}
MONTHLY = {"utilisation_pct": 28.57, "effective_utilisation_pct": 15.47, "capacity_utilisation_pct": 58.38,
           "part_count_total": 256}


def _payload():
    return {"utilization": 28.47, "effective_utilization": 15.27, "capacity_utilization": 59.22, "oee": 7.02,
            "production_count": 250, "start_date": "2026-05-01", "end_date": "2026-05-31", "factory": dict(CALENDAR)}


@pytest.fixture
def svc(monkeypatch):
    asked = []

    def period(_svc, start, end):
        s, e = engine._to_date(start), engine._to_date(end)
        return TimeWindow(dt.datetime.combine(s, dt.time(7)), dt.datetime.combine(e + dt.timedelta(days=1), dt.time(7)))
    monkeypatch.setattr(engine, "_period", period)

    def oee(ids, w):
        asked.append(w)
        return SimpleNamespace(status=Status.SUCCESS, data=dict(MONTHLY))
    return SimpleNamespace(oee=oee, asked=asked)


@pytest.mark.parametrize("start,end,whole", [
    ("2026-05-01", "2026-05-31", True), ("2026-02-01", "2026-02-28", True), ("2024-02-01", "2024-02-29", True),
    ("2026-05-01", "2026-05-30", False), ("2026-05-02", "2026-05-31", False), ("2026-05-01", "2026-06-30", False),
])
def test_whole_month_detection(start, end, whole):
    assert engine._whole_month(start, end) is whole


def test_whole_month_uses_factory_datas_32_day_window(svc):
    p = _payload()
    engine._apply_monthly_utilization(svc, "_M01", "2026-05-01", "2026-05-31", p)
    assert svc.asked == [TimeWindow(dt.datetime(2026, 5, 1, 7), dt.datetime(2026, 6, 2, 7))]
    assert (p["utilization"], p["effective_utilization"], p["capacity_utilization"]) == (28.57, 15.47, 58.38)
    assert p["oee"] == 7.02 and p["production_count"] == 250          # OEE report values stay on the calendar month
    assert p["calendar_month_utilization"]["utilization"] == 28.47
    assert p["utilization_basis"]["extra_day"] == "2026-06-01"


def test_part_month_is_unchanged(svc):
    p = _payload()
    engine._apply_monthly_utilization(svc, "_M01", "2026-05-01", "2026-05-15", p)
    assert svc.asked == [] and p["utilization"] == 28.47 and "utilization_basis" not in p


def test_current_month_is_unchanged_until_the_extra_day_ends(svc):
    today = dt.date.today()
    start = today.replace(day=1)
    end = (start.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    p = _payload()
    engine._apply_monthly_utilization(svc, "_M01", start.isoformat(), end.isoformat(), p)
    assert svc.asked == [] and "utilization_basis" not in p


def test_answer_says_the_month_includes_the_extra_day(svc):
    p = _payload()
    engine._apply_monthly_utilization(svc, "_M01", "2026-05-01", "2026-05-31", p)
    text = ab.oee_answer(p, p, "Utilization of HMC-2 in May 2026", "HMC-2", "utilization")
    assert "28.57%" in text and "Monthly Utilization report" in text and "2026-06-02 07:00" in text


def test_monthly_answer_uses_the_reports_total_output(svc):
    """FactoryDB's Monthly Utilization report for HMC -2, May 2026: Total Output 256 (with 1 June); OEE report: 250."""
    p = _payload()
    engine._apply_monthly_utilization(svc, "_M01", "2026-05-01", "2026-05-31", p)
    assert p["utilization_basis"]["output"] == 256 and p["production_count"] == 250
    text = ab.oee_answer(p, p, "Utilization of HMC-2 in May 2026", "HMC-2", "utilization")
    assert "counts 256 parts" in text and "calendar month alone has 250" in text
    oee_text = ab.oee_answer(p, p, "OEE of HMC-2 in May 2026", "HMC-2", None)
    assert "256" not in oee_text and "250 parts" in oee_text            # the OEE answer stays on the calendar month
