"""Multi-day / multi-shift OEE follows FactoryDB's report: the headline is the PLAIN average of the listed daily (or
shift) OEE values, rounded like the UI's toFixed(2); the pooled whole-period OEE is kept for the details.

Reference (NOVA-02, 22-23 Jun 2026, FactoryDB OEE report, date-wise): 22 Jun 0 %, 23 Jun 73.27 % ->
'Average OEE : 36.63 %'; the bot's pooled value for the same period was 38.59 %."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from analytics import analytics_engine as eng
from factory_data.dotnet_compat import dotnet_round, js_to_fixed2
from factory_data.results import Result
from factory_data.window import TimeWindow
from llm import answer_builder as ab
from tests.test_coverage_shift_answers import _shift_oee


def test_js_to_fixed2_matches_factory_data_banner_not_dotnet_round():
    assert js_to_fixed2((0 + 73.27) / 2) == 36.63          # FactoryDB shows 36.63
    assert dotnet_round((0 + 73.27) / 2, 2) == 36.64       # .NET Math.Round would differ
    assert js_to_fixed2((0 + 0 + 0 + 40.72 + 87.97 + 90.13) / 6) == 36.47   # FactoryDB shift-wise banner
    assert js_to_fixed2(1.005) == 1.0 and js_to_fixed2(0.125) == 0.13      # exact binary value, ties up


_DAILY = {date(2026, 6, 22): dict(oee_pct=0.0, availability_pct=100.0, performance_pct=0.0, quality_pct=100.0,
                                  part_count_total=32, performance_basis_missing=True),
          date(2026, 6, 23): dict(oee_pct=73.27, availability_pct=100.0, performance_pct=73.27, quality_pct=100.0,
                                  part_count_total=79)}


def _days(svc, s, e):
    return [(d, TimeWindow(datetime(d.year, d.month, d.day, 7), datetime(d.year, d.month, d.day, 7) + timedelta(1)))
            for d in (date(2026, 6, 22), date(2026, 6, 23))]


def test_period_oee_headline_is_plain_daily_average_with_pooled_kept():
    svc = SimpleNamespace(oee=lambda ids, w: Result.success(dict(_DAILY[w.start.date()])))
    payload = {"oee": 38.59, "availability": 100.0, "performance": 38.59, "quality": 100.0}
    with patch("analytics.engine.oee._day_windows", side_effect=_days):
        eng._apply_daily_average(svc, "M2", "2026-06-22", "2026-06-23", payload)
    assert payload["oee"] == 36.63 and payload["performance"] == 36.63 and payload["availability"] == 100.0
    assert payload["pooled"]["oee"] == 38.59
    assert payload["oee_basis"] == "daily_average" and payload["days_in_average"] == 2
    assert [d["oee"] for d in payload["daily"]] == [0.0, 73.27]


def test_day_without_records_is_left_out_not_counted_as_zero():
    def oee(ids, w):
        d = w.start.date()
        return Result.no_data("none") if d == date(2026, 6, 22) else Result.success(dict(_DAILY[d]))
    payload = {"oee": 73.27, "availability": 100.0, "performance": 73.27, "quality": 100.0}
    with patch("analytics.engine.oee._day_windows", side_effect=_days):
        eng._apply_daily_average(SimpleNamespace(oee=oee), "M2", "2026-06-22", "2026-06-23", payload)
    assert payload["oee"] == 73.27 and payload["days_without_value"] == 1


def test_long_range_keeps_pooled_value_and_says_why(monkeypatch):
    monkeypatch.setenv("MFGAI_MAX_SHIFT_ANALYTICS_DAYS", "1")
    payload = {"oee": 38.59}
    with patch("analytics.engine.oee._day_windows", side_effect=_days):
        eng._apply_daily_average(SimpleNamespace(oee=None), "M2", "2026-06-22", "2026-06-23", payload)
    assert payload["oee"] == 38.59 and "pooled" not in payload and payload["daily_average_skipped"]


def test_oee_answer_states_daily_average_and_puts_pooled_in_details():
    data = {"start_date": "2026-06-22", "end_date": "2026-06-23", "oee": 36.63, "availability": 100.0,
            "performance": 36.63, "quality": 100.0, "production_count": 111, "oee_basis": "daily_average",
            "pooled": {"oee": 38.59, "availability": 100.0, "performance": 38.59, "quality": 100.0},
            "daily": [{"date": "2026-06-22", "oee": 0.0, "performance_basis_missing": True},
                      {"date": "2026-06-23", "oee": 73.27}], "days_without_value": 0}
    text = ab.oee_answer(data, {"state": "SUCCESS"}, "OEE of NOVA-02 from 22 to 23 June 2026", "NOVA-02")
    main, details = ab.split_details(text)
    assert "36.63%" in main and "plain average of 2 daily OEE values" in main
    assert "22 Jun 2026 0" in main and "23 Jun 2026 73.27%" in main
    assert "whole period as one aggregate" not in text
    assert "38.59%" in details and "Pooled over the whole period" in details
    assert "on 22 Jun 2026" in text                       # the 'NA' cycle-time note names the day only


def test_shift_utilization_is_reported_and_averaged_like_factory_data():
    """FactoryDB Daily And OEE, Shift option (NOVA-02, 23 Jun 2026): utilization 42.43 / 80.30 / 85.30 %,
    'Average Utilization : 69.34 %' (plain mean); utilization = operation time / power time."""
    from analytics import shift_analytics as sa
    rows = [{"oee": 40.72, "availability": 100.0, "performance": 40.72, "quality": 100.0, "utilization": 42.43},
            {"oee": 87.97, "availability": 100.0, "performance": 87.97, "quality": 100.0, "utilization": 80.30},
            {"oee": 90.13, "availability": 100.0, "performance": 90.13, "quality": 100.0, "utilization": 85.30}]
    means = sa._plain_means(rows)
    assert means["utilization"] == 69.34 and means["oee"] == 72.94
    pool = sa._empty_pool()
    pool.update(at=30600.0, pt=26820.0, ot=11380.0, perf_calc=0)        # shift A: OT 03:09:40 / PT 07:27:00
    assert sa._oee_from_pool(pool)["utilization"] == 42.43
    assert "utilization" in sa.SUPPORTED_METRICS and "utilization" in ap_shift_metrics()


def ap_shift_metrics():
    from llm import analytics_patterns
    sel = analytics_patterns.select("Shift wise utilization of NOVA-02", lambda q, allow_fallback_span=False: ["M2"])
    assert sel["function"] == "get_shift_analytics" and sel["arguments"]["metric"] == "utilization"
    return analytics_patterns.SHIFT_METRICS


def test_shift_answer_shows_utilization_column_and_average():
    data = {"machine_name": "NOVA-02", "metric": "oee", "value_key": "oee", "start_date": "2026-06-23",
            "end_date": "2026-06-23", "comparable": True,
            "shifts": [{"shift": "A", "covered": 1, "oee": 40.72, "availability": 100.0, "performance": 40.72,
                        "quality": 100.0, "utilization": 42.43},
                       {"shift": "B", "covered": 1, "oee": 87.97, "availability": 100.0, "performance": 87.97,
                        "quality": 100.0, "utilization": 80.30}],
            "average_over_occurrences": {"oee": 64.35, "utilization": 61.37, "occurrences": 2}}
    text = ab.shift_answer(data, {}, "shift wise oee of NOVA-02", str)
    assert "utilization 42.43%" in text and "Average Utilization 61.37%" in text


def test_shift_values_are_plain_means_of_occurrences_with_pooled_kept():
    import tests.test_coverage_shift_answers as cs
    from datetime import date as d
    base = cs._fake_shift_oee

    def with_pct(sop_by_day):
        inner = base(sop_by_day)

        def fake(repo, mid, w, now=None):
            r = inner(repo, mid, w, now)
            perf = 100.0 * r.data["inputs_seconds"]["SOP"] / 3600.0
            r.data.update(oee_pct=perf, performance_pct=perf)
            return r
        return fake
    # day 1: SOP 0 (performance 0 %); day 2: SOP 1800 of 3600 s -> 50 %
    with patch.object(cs, "_fake_shift_oee", side_effect=with_pct):
        out = _shift_oee({d(2026, 11, 3): 0, d(2026, 11, 4): 1800, d(2026, 11, 5): 1800})
    for s in out["data"]["shifts"]:
        occ = [o for o in out["data"]["occurrences"] if o["shift_id"] == s["shift_id"] and o.get("oee") is not None]
        assert s["oee"] == js_to_fixed2(sum(o["oee"] for o in occ) / len(occ))
        assert "pooled" in s and s["pooled"]["oee"] is not None
    avg = out["data"]["average_over_occurrences"]
    occ = [o for o in out["data"]["occurrences"] if o.get("oee") is not None]
    assert avg["occurrences"] == len(occ)
    assert avg["oee"] == js_to_fixed2(sum(o["oee"] for o in occ) / len(occ))
