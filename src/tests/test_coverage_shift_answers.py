"""Regression tests: coverage classification, coverage-aware comparisons (scenarios A-E), shift-wise analytics,
question-aware answers and their presentation. All data here is synthetic and machine-agnostic."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from analytics import coverage
from analytics import shift_analytics
from factory_data import production_screen
from factory_data.common import prepare
from factory_data.oee import OeeInputs, compute_oee
from factory_data.results import Result
from factory_data.window import TimeWindow
from llm import analytics_patterns
from llm import answer_builder as ab
from tests.factory_data_p2.fake_repo import FakeRepo, machine as fake_machine


# shift-occurrence classification
NOW = datetime(2026, 11, 6, 9, 0)


@pytest.mark.parametrize("start,end,rows,first,expected", [
    (datetime(2026, 11, 6, 7), datetime(2026, 11, 6, 15, 30), True, None, "SUCCESS"),
    (datetime(2026, 11, 6, 15, 30), datetime(2026, 11, 7), False, None, "NOT_STARTED"),
    (datetime(2026, 11, 5), datetime(2026, 11, 5, 7), False, datetime(2026, 11, 5, 10, 31), "OUTSIDE_RECORDED_HISTORY"),
    (datetime(2026, 11, 5, 15, 30), datetime(2026, 11, 6), False, datetime(2026, 1, 1), "NO_DATA"),
])
def test_classify_shift_separates_gaps_from_future_and_pre_history(start, end, rows, first, expected):
    assert production_screen.classify_shift(start, end, rows, NOW, first) == expected


# Production screen: shifts that have not started are not gaps
class _ScreenRepo(FakeRepo):
    """Three configured shifts; rows exist only before ``now``; history starts at ``first``."""

    def __init__(self, now, first, last):
        super().__init__()
        self.now_value, self.first, self.last = now, first, last
        self.machines = {"MX": fake_machine("MX", machine_name="Machine X")}

    def shift_rows(self):
        return [{"slno": 1, "name": "A", "start": datetime(2000, 1, 1, 7), "end": datetime(2000, 1, 1, 15, 30)},
                {"slno": 2, "name": "B", "start": datetime(2000, 1, 1, 15, 30), "end": datetime(2000, 1, 2, 0)},
                {"slno": 3, "name": "C", "start": datetime(2000, 1, 1, 0), "end": datetime(2000, 1, 1, 7)}]

    def machine_history_bounds(self, mid):
        return {"status": "OK", "min": self.first, "max": self.last}

    def history_rows_exist(self, mid, w):
        return w.end >= self.first and w.start <= self.last

    def production_screen_shift_rows(self, m, w, shift_end, known_views=None, counter_lookback_start=None):
        if not self.history_rows_exist(m.machine_id, w):
            return []
        return [{"machine_id": m.machine_id, "program": "P", "product_id": "X", "work_order_id": "W",
                 "standard_cycle_time": "1M", "starttime": w.start + timedelta(minutes=n), "endtime": w.start,
                 "duration": timedelta(minutes=1), "tpct": n, "tpctcount": 1, "runningtime": 60, "othertime": 0}
                for n in range(3)]


def _screen(repo, start, end):
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"MX"}):
        return production_screen.calculate(1, ["MX"], start, end, service=SimpleNamespace(repo=repo))


def test_future_shifts_do_not_make_a_fully_recorded_period_partial():
    repo = _ScreenRepo(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 1), last=datetime(2026, 11, 6, 8, 59))
    result = _screen(repo, "2026-11-05", "2026-11-06")
    cov = result["data"]["machines"][0]["coverage"]
    assert cov["gap_shifts"] == 0
    assert cov["not_started_shifts"] == 2           # 06 Nov shifts B and C have not begun
    assert cov["in_progress"] is True
    assert cov["state"] == "COMPLETE" and result["state"] == "SUCCESS"


def test_period_before_first_record_is_uncovered_but_not_a_gap():
    repo = _ScreenRepo(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 5, 16), last=datetime(2026, 11, 6, 8))
    result = _screen(repo, "2026-11-05", "2026-11-05")
    cov = result["data"]["machines"][0]["coverage"]
    assert cov["outside_history_shifts"] == 1 and cov["gap_shifts"] == 0
    assert cov["state"] == "PARTIAL"                 # the requested shift A precedes the first record


def test_real_gap_inside_history_stays_partial_and_is_never_zero():
    class Gappy(_ScreenRepo):
        def history_rows_exist(self, mid, w):
            return super().history_rows_exist(mid, w) and w.start.date() != date(2026, 11, 3)
    repo = Gappy(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 1), last=datetime(2026, 11, 6, 8))
    result = _screen(repo, "2026-11-02", "2026-11-04")
    m = result["data"]["machines"][0]
    assert m["coverage"]["gap_shifts"] >= 1 and m["coverage"]["state"] == "PARTIAL"
    assert all(r["production"] is None for r in m["daily_data"] if r["state"] == "NO_DATA")


def test_prepare_does_not_report_future_days_as_without_records():
    repo = FakeRepo()
    repo.machines = {"MX": fake_machine("MX")}
    repo.now_value = datetime(2026, 11, 6, 9)
    repo.supports_source_daily_view_fallback = True
    repo.history_days_with_rows = lambda mid, w: [date(2026, 11, 5), date(2026, 11, 6)]
    prep = prepare(repo, "MX", TimeWindow(datetime(2026, 11, 5), datetime(2026, 11, 8)))
    assert prep.no_history_days == []


# coverage scenarios A-E
class _CovRepo:
    def __init__(self, spans, gaps=None, now=datetime(2026, 11, 6, 9)):
        self.spans, self.gaps, self.now = spans, gaps or {}, now
        self.settings = SimpleNamespace(effective_stale_after_seconds=lambda: 30, frequency_seconds=5)

    def history_bounds_in_window(self, mid, w):
        span = self.spans.get(mid)
        if not span:
            return None
        first, last = max(span[0], w.start), min(span[1], w.end)
        return {"min": first, "max": last} if first <= last else None

    def history_days_with_rows(self, mid, w):
        d, out = w.start.date(), []
        while d <= w.end.date():
            if d not in self.gaps.get(mid, ()):
                out.append(d)
            d += timedelta(days=1)
        return out

    def server_now(self):
        return self.now


def _assess(spans, gaps=None, window=(datetime(2026, 11, 1), datetime(2026, 11, 6, 9))):
    repo = _CovRepo(spans, gaps)
    svc = SimpleNamespace(repo=repo, _now=repo.server_now)
    return coverage.assess(svc, list(spans), TimeWindow(*window))


def test_scenario_a_all_machines_cover_the_period():
    cov = _assess({"M1": (datetime(2026, 11, 1), datetime(2026, 11, 6, 9)),
                   "M2": (datetime(2026, 11, 1, 0, 0, 10), datetime(2026, 11, 6, 8, 59, 50))})
    assert cov["scenario"] == "A" and cov["comparable"]


def test_scenario_a_identical_partial_span_is_comparable_with_shared_limitation():
    span = (datetime(2026, 11, 5, 10, 31), datetime(2026, 11, 6, 9))
    cov = _assess({"M1": span, "M2": span, "M3": span})
    assert cov["scenario"] == "A" and cov["comparable"] and cov["shared_limitation"]


def test_scenario_b_same_span_different_gaps():
    span = (datetime(2026, 11, 1), datetime(2026, 11, 6, 9))
    cov = _assess({"M1": span, "M2": span}, gaps={"M2": {date(2026, 11, 3)}})
    assert cov["scenario"] == "B" and not cov["comparable"]


def test_scenario_c_different_spans_get_a_common_window():
    cov = _assess({"LONG": (datetime(2026, 11, 1), datetime(2026, 11, 6, 9)),
                   "SHORT": (datetime(2026, 11, 5, 10, 31), datetime(2026, 11, 6, 9))})
    assert cov["scenario"] == "C" and not cov["comparable"]
    assert cov["common_window"]["start"].startswith("2026-11-05 10:31")
    assert set(cov["common_eligible"]) == {"LONG", "SHORT"} and cov["common_comparable"]
    assert coverage.common_window(cov) is not None
    assert "_common_tw" not in coverage.public(cov)


def test_scenario_d_no_overlap():
    cov = _assess({"M1": (datetime(2026, 11, 1), datetime(2026, 11, 2)),
                   "M2": (datetime(2026, 11, 4), datetime(2026, 11, 6, 9))})
    assert cov["scenario"] == "D" and cov["common_window"] is None


def test_scenario_e_machine_without_records_is_listed_not_zero():
    span = (datetime(2026, 11, 1), datetime(2026, 11, 6, 9))
    cov = _assess({"M1": span, "M2": span, "EMPTY": None})
    assert cov["without_records"] == ["EMPTY"]
    assert cov["machines"]["EMPTY"]["state"] == "NO_RECORDS"
    assert cov["scenario"] == "A"


def test_one_record_on_the_same_day_is_not_equivalent_coverage():
    # both machines have records on 05 Nov, but one only from 22:00: spans differ -> not comparable as-is
    cov = _assess({"M1": (datetime(2026, 11, 5), datetime(2026, 11, 6, 9)),
                   "M2": (datetime(2026, 11, 5, 22), datetime(2026, 11, 6, 9))},
                  window=(datetime(2026, 11, 5), datetime(2026, 11, 6, 9)))
    assert cov["scenario"] == "C" and not cov["comparable"]


def test_shared_shift_production_uses_only_shifts_every_machine_recorded():
    machines = [
        {"machine_id": "M1", "daily_data": [{"date": "d1", "shift_id": 1, "state": "SUCCESS", "production": 5},
                                            {"date": "d1", "shift_id": 2, "state": "SUCCESS", "production": 7}]},
        {"machine_id": "M2", "daily_data": [{"date": "d1", "shift_id": 1, "state": "SUCCESS", "production": 3},
                                            {"date": "d1", "shift_id": 2, "state": "NO_DATA", "production": None}]},
    ]
    shared = coverage.shared_shift_production(machines, ["M1", "M2"])
    assert shared["shift_count"] == 1 and shared["values"] == {"M1": 5, "M2": 3}


# shift-wise OEE: pooled FactoryDB inputs, never averaged percentages
def test_shift_oee_pools_inputs_instead_of_averaging_percentages():
    a = dict(at=1000.0, pt=1000.0, ct=0.0, ot=0.0, tgit=100.0, tsit=0.0, sop=800.0, parts=10.0, rejected=0.0)
    b = dict(at=1000.0, pt=1000.0, ct=0.0, ot=0.0, tgit=500.0, tsit=0.0, sop=100.0, parts=10.0, rejected=5.0)
    pool = shift_analytics._empty_pool()
    for x in (a, b):
        for k, v in x.items():
            pool[k] += v
    pool["perf_calc"] = 0
    pooled = shift_analytics._oee_from_pool(pool)
    expected = compute_oee(OeeInputs(2000, 2000, 0, 0, 600, 0, 900, 20, 5, 0))
    assert pooled["oee"] == round(expected.oee * 100, 2)
    one = compute_oee(OeeInputs(**{**{k: a[k] for k in ("at", "pt", "ct", "ot", "tgit", "tsit", "sop")},
                                   "parts_for_quality": 10, "rejected": 0, "oee_perf_calc": 0}))
    two = compute_oee(OeeInputs(**{**{k: b[k] for k in ("at", "pt", "ct", "ot", "tgit", "tsit", "sop")},
                                   "parts_for_quality": 10, "rejected": 5, "oee_perf_calc": 0}))
    assert pooled["oee"] != round((one.oee + two.oee) / 2 * 100, 2)


def test_shift_range_limit_is_configurable_and_explained(monkeypatch):
    monkeypatch.setenv("MFGAI_MAX_SHIFT_ANALYTICS_DAYS", "3")
    repo = _ScreenRepo(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 1), last=datetime(2026, 11, 6, 8))
    svc = SimpleNamespace(repo=repo, _now=lambda: datetime(2026, 11, 6, 9))
    out = shift_analytics.calculate(svc, "MX", date(2026, 11, 1), date(2026, 11, 5), "oee")
    assert out["state"] == "UNAVAILABLE" and out["reason_code"] == "SHIFT_RANGE_TOO_LONG"


def test_shift_downtime_marks_not_started_and_sums_seconds():
    repo = _ScreenRepo(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 1), last=datetime(2026, 11, 6, 8, 59))
    svc = SimpleNamespace(repo=repo, _now=lambda: datetime(2026, 11, 6, 9))
    fake = lambda r, mid, w: Result.success({"total_downtime_seconds": 600, "recorded_seconds": 100, "reasons": []})
    with patch("factory_data.downtime.get_downtime", side_effect=fake):
        out = shift_analytics.calculate(svc, "MX", date(2026, 11, 5), date(2026, 11, 6), "downtime")
    shifts = {s["shift"]: s for s in out["data"]["shifts"]}
    assert shifts["A"]["downtime_minutes"] == 20.0            # two occurrences x 600 s
    assert shifts["B"]["not_started"] == 1 and shifts["C"]["not_started"] == 1
    assert out["data"]["comparable"] is True


def _fake_shift_oee(sop_by_day):
    """get_oee stand-in: each occurrence produced 10 parts; SOP depends on the day (0 = no std cycle time)."""
    def fake(repo, mid, w, now=None):
        sop = float(sop_by_day[w.start.date()])
        data = {"oee_pct": None, "availability_pct": 100.0, "performance_pct": None, "quality_pct": 100.0,
                "part_count_total": 10, "rejected_count": 0, "oee_perf_calc": 0,
                "inputs_seconds": {"AT": 3600, "PT": 3600, "CT": 0, "OT": 3600, "TGIT": 0, "TSIT": 0, "SOP": sop}}
        if sop == 0:
            data["performance_basis_missing"] = True
        return Result.success(data)
    return fake


def _shift_oee(sop_by_day):
    repo = _ScreenRepo(now=datetime(2026, 11, 6, 9), first=datetime(2026, 11, 1), last=datetime(2026, 11, 6, 8, 59))
    svc = SimpleNamespace(repo=repo, _now=lambda: datetime(2026, 11, 6, 9))
    with patch("factory_data.oee.get_oee", side_effect=_fake_shift_oee(sop_by_day)):
        return shift_analytics.calculate(svc, "MX", date(2026, 11, 3), date(2026, 11, 4), "oee")


def test_day_without_cycle_time_does_not_mark_pooled_shift_whose_other_day_has_one():
    # 03 Nov ran programs with std cycle time 'NA' (SOP 0); 04 Nov has a real cycle time (SOP > 0)
    out = _shift_oee({date(2026, 11, 3): 0, date(2026, 11, 4): 1800,
                      date(2026, 11, 5): 1800})
    shifts = out["data"]["shifts"]
    assert shifts and all(not s.get("performance_basis_missing") for s in shifts)
    assert all(s["performance"] and s["performance"] > 0 for s in shifts)
    flagged = [o for o in out["data"]["occurrences"] if o.get("performance_basis_missing")]
    assert flagged and all(o["date"] == "2026-11-03" for o in flagged)    # the 'NA' day stays visible per occurrence
    common = (out.get("data") or {}).get("common_days")
    if common:
        assert all(not s.get("performance_basis_missing") for s in common["shifts"])


def test_pooled_shift_is_marked_when_no_occurrence_has_a_cycle_time():
    out = _shift_oee({date(2026, 11, 3): 0, date(2026, 11, 4): 0, date(2026, 11, 5): 0})
    shifts = out["data"]["shifts"]
    assert shifts and all(s.get("performance_basis_missing") for s in shifts)
    assert all(s["performance"] == 0 for s in shifts)


# routing
def _extract(ids):
    return lambda q, allow_fallback_span=False: ids


@pytest.mark.parametrize("query,metric", [
    ("Which configured shift has the best OEE on HMC-2?", "oee"),
    ("Show shift-wise downtime for VTL-4.", "downtime"),
    ("Which shift has the lowest availability on VC-38?", "availability"),
    ("Show rejections by shift for VC-38", "rejection"),
])
def test_shift_wise_metric_questions_route_to_shift_analytics(query, metric):
    sel = analytics_patterns.select(query, _extract(["MID"]))
    assert sel["function"] == "get_shift_analytics"
    assert sel["arguments"] == {"metric": metric, "machine_id": "MID"}


def test_shift_wise_setup_keeps_an_explicit_unsupported_answer():
    sel = analytics_patterns.select("Show shift-wise setup time for VC-38.", _extract(["MID"]))
    assert sel["deterministic"] == "unsupported_shift_metric"


def test_shift_analytics_is_registered_and_schema_declares_required_params():
    from backend.function_registry import FUNCTION_REGISTRY
    from llm.function_schemas import FUNCTION_SCHEMAS
    assert "get_shift_analytics" in FUNCTION_REGISTRY
    schema = next(s for s in FUNCTION_SCHEMAS if s["name"] == "get_shift_analytics")
    assert schema["parameters"]["required"] == ["machine_id", "start_date", "end_date"]


# answers
_OEE = {"machine_id": "MID", "start_date": "2026-11-05", "end_date": "2026-11-06", "oee": 38.69,
        "availability": 87.56, "performance": 47.59, "quality": 92.86, "production_count": 28, "rejection_count": 2}


def test_lowest_oee_component_is_stated_explicitly():
    text = ab.oee_answer(_OEE, {"state": "SUCCESS"}, "Which OEE component is lowest for VC-38?", "VC-38")
    first = text.split("\n")[0]
    assert "Performance is the lowest OEE component for VC-38" in first and "47.59%" in first
    assert "MID" not in text                              # no internal machine id in prose


def test_highest_component_question_names_the_highest():
    text = ab.oee_answer(_OEE, {"state": "SUCCESS"}, "Which OEE factor is highest for VC-38?", "VC-38")
    assert text.startswith("**Quality is the highest OEE component") and "92.86%" in text.split("\n")[0]


def test_in_progress_oee_is_answered_with_one_limitation():
    raw = {"state": "PARTIAL", "reason_code": "PERIOD_IN_PROGRESS",
           "message": "The period has not ended; these values cover ...",
           "warnings": ["Part-count and time inputs use 15-minute daily-view buckets selected by bucket start time "
                        "(FactoryDB rule).", "The period crosses midnight: FactoryDB daily views include ..."]}
    text = ab.oee_answer(_OEE, raw, "What is the OEE of VC-38?", "VC-38")
    assert text.startswith("**OEE for VC-38**")
    assert text.count("still running") == 1
    main, details = ab.split_details(text)
    assert "15-minute" not in main and "FactoryDB daily views" not in main   # technical notes move to the details
    assert "reading taken exactly at midnight" in main                       # plain-language reason stays visible
    assert "15-minute" in details


def test_status_answer_states_only_recorded_facts():
    row = {"status": "SUCCESS", "machine_id": "MID", "machine_name": "HMC -2", "state": "IDLE",
           "status_duration_seconds": 535, "downtime_name": "Setting Time(M2)", "program": "O9004",
           "current_part_count": "11", "target_part_count": "1", "age_seconds": 10}
    text = ab.status_answer([row], lambda m: m)
    assert text.startswith("**HMC -2 is idle (stopped)** and has been for 8 minutes.")
    assert "\n" not in text                       # one paragraph of sentences, no bullet list
    assert "Setting Time(M2)" in text
    for unsupported in ("ready", "resume", "should", "recommend", "MID"):
        assert unsupported not in text


def test_stale_status_explains_threshold_and_sample_interval():
    row = {"status": "STALE", "machine_id": "MID", "machine_name": "VTL-4", "last_recorded_state": "WORKING",
           "age_seconds": 34, "stale_after_seconds": 30, "sample_interval_seconds": 5}
    text = ab.status_answer([row], lambda m: m)
    assert "34 s old" in text and "30 s" in text and "every 5 s" in text
    assert "last recorded state was running" in text


def test_ranking_without_comparable_coverage_does_not_name_a_definitive_winner():
    data = {"metric": "production", "order": "desc", "start_date": "2023-01-01", "end_date": "2026-11-06",
            "ranking": [{"machine_id": "L", "machine_name": "Long", "value": 900, "partial_coverage": True},
                        {"machine_id": "S", "machine_name": "Short", "value": 30, "partial_coverage": True}],
            "coverage": {"scenario": "C"},
            "common_period": {"available": True, "basis": "shared_shifts", "shift_count": 4, "comparable": True,
                              "ranking": [{"machine_id": "S", "machine_name": "Short", "value": 40},
                                          {"machine_id": "L", "machine_name": "Long", "value": 35}],
                              "top": {"machine_id": "S", "machine_name": "Short", "value": 40}}}
    text = ab.ranking_answer(data, "Which machine produced the most?", lambda m: m)
    assert text.startswith("Over the period that every machine recorded, **Short**")
    assert "Comparing like for like over the shifts in which every machine has records (4 shifts), the order is " \
           "Short (40 parts) and Long (35 parts)." in text


def test_ranking_with_comparable_coverage_names_the_winner():
    data = {"metric": "availability", "order": "desc", "start_date": "2026-11-05", "end_date": "2026-11-06",
            "ranking": [{"machine_id": "A", "machine_name": "Alpha", "value": 90.0},
                        {"machine_id": "B", "machine_name": "Beta", "value": 80.0}],
            "top": {"machine_id": "A", "machine_name": "Alpha", "value": 90.0}, "coverage": {"scenario": "A"}}
    text = ab.ranking_answer(data, "Which machine has the highest availability?", lambda m: m)
    assert text.startswith("**Alpha** has the highest availability") and "90.00%" in text


def test_shift_answer_names_best_shift_only_when_comparable():
    data = {"machine_id": "MID", "machine_name": "HMC -2", "metric": "oee", "value_key": "oee",
            "start_date": "2026-11-05", "end_date": "2026-11-06", "comparable": True,
            "shifts": [{"shift": "A", "oee": 40.0, "covered": 2}, {"shift": "B", "oee": 55.5, "covered": 1}]}
    text = ab.shift_answer(data, {"warnings": []}, "Which configured shift has the best OEE on HMC-2?", lambda m: m)
    assert text.startswith("**Shift B has the highest OEE on HMC -2**") and "55.50%" in text
    data["comparable"] = False
    text = ab.shift_answer(data, {"warnings": []}, "Which configured shift has the best OEE on HMC-2?", lambda m: m)
    assert "not a definitive comparison" in text


def test_limitations_are_deduplicated_and_technical_notes_hidden():
    block = ab.limitations_block(["Some days have no records.", "Some days have no records.",
                                  "The period crosses midnight: FactoryDB daily views include the record ...", ""])
    main, details = ab.split_details(block)
    assert block.count("Some days have no records.") == 1 and "midnight" not in main and "midnight" in details


def test_partial_result_is_answered_from_the_question_not_a_generic_banner():
    from llm import assistant
    result = {"status": "error", "state": "PARTIAL", "reason_code": "PERIOD_IN_PROGRESS",
              "message": "The period has not ended; these values cover ...", "data": dict(_OEE), "warnings": []}
    with patch.object(assistant, "_machine_name_only", return_value="VC-38"):
        resp = assistant._tool_error_response("calculate_oee", {"machine_id": "MID"}, result,
                                              "Which OEE component is lowest for VC-38?")
    # the machine is named with its ID ("Name (ID)"), as in every OEE answer
    assert resp["reply"].startswith("**Performance is the lowest OEE component for VC-38**")  # name only, no ID
    assert resp["raw_data"]["presentation"]["limitations_in_summary"] is True
    assert resp["error"] is False


def test_all_shifts_tied_is_stated_as_no_difference():
    data = {"machine_id": "MID", "machine_name": "M", "metric": "oee", "value_key": "oee", "comparable": True,
            "start_date": "2026-11-05", "end_date": "2026-11-05",
            "shifts": [{"shift": s, "oee": 0.0, "covered": 1} for s in ("A", "B", "C")]}
    text = ab.shift_answer(data, {"warnings": []}, "Which shift has the best OEE?", lambda m: m)
    assert text.startswith("**All configured shifts of M have the same OEE**") and " has the highest" not in text


def test_production_comparison_with_different_coverage_adds_like_for_like_shifts():
    def machine(mid, name, total, states):
        return {"machine_id": mid, "machine_name": name, "total_production": total,
                "coverage": {"state": "PARTIAL", "recorded_start": "x", "recorded_end": "y"},
                "daily_data": [{"date": "d", "shift_id": i, "state": s, "production": p}
                               for i, (s, p) in enumerate(states, 1)]}
    data = {"start_date": "2026-06-01", "end_date": "2026-11-06",
            "machines": [machine("L", "Long", 900, [("SUCCESS", 400), ("SUCCESS", 20)]),
                         machine("S", "Short", 27, [("NO_DATA", None), ("SUCCESS", 27)])]}
    text = ab.production_answer(data, {"state": "PARTIAL"}, "Compare production of Long and Short", lambda m: m)
    assert "incomplete" in text.split("\n")[0]
    assert "over the 1 shifts in which every machine has records, Short produced 27 and Long produced 20" in text
    assert "**Short** produced the most" in text


def test_running_status_does_not_present_retained_downtime_fields_as_active():
    # Verified on the FactoryDB DB: running samples keep the previous stop's commondowntime code (1,796 of 1,853
    # idle->running transitions), so it is not an active downtime while the machine runs.
    row = {"status": "SUCCESS", "machine_id": "MID", "machine_name": "HMC -2", "state": "WORKING",
           "status_duration_seconds": 180, "downtime_code": "999", "downtime_name": "Others(M999)",
           "alarm_code": "-1", "program": "O9004", "current_part_count": "20", "target_part_count": "1",
           "age_seconds": 12}
    text = ab.status_answer([row], lambda m: m)
    assert text.startswith("**HMC -2 is running** and has been for 3 minutes.")
    for absent in ("Others", "M999", "downtime", "ahead", "schedule", "severity"):
        assert absent not in text


def test_shift_answer_uses_days_on_which_every_shift_recorded():
    data = {"machine_id": "MID", "machine_name": "M", "metric": "oee", "value_key": "oee", "comparable": False,
            "start_date": "2026-10-24", "end_date": "2026-11-06",
            "shifts": [{"shift": "A", "oee": 50.0, "covered": 2, "no_data": 12},
                       {"shift": "B", "oee": 40.0, "covered": 1, "no_data": 12}],
            "common_days": {"days": ["2026-11-05"], "day_count": 1,
                            "shifts": [{"shift": "A", "oee": 45.0}, {"shift": "B", "oee": 48.0}]}}
    text = ab.shift_answer(data, {"warnings": []}, "Which shift has the best OEE?", lambda m: m,
                           "No period was named, so the most recent 14 day(s) ...")
    assert text.startswith("**Shift B has the highest OEE on M**: **48.00%**, over the 1 production day(s)")
    assert "No period was named" in text


def test_comparison_with_different_spans_leads_with_the_common_period_result():
    rows = [{"machine_id": "L", "machine_name": "Long", "downtime": 9000.0, "coverage": {"state": "COVERED",
             "first": "2023-01-12 15:06:00", "last": "2026-11-06 09:00:00", "gap_days_count": 271}},
            {"machine_id": "S", "machine_name": "Short", "downtime": 500.0, "coverage": {"state": "COVERED",
             "first": "2026-11-05 10:31:00", "last": "2026-11-06 09:00:00", "gap_days_count": 0}}]
    raw = {"coverage": {"scenario": "C"},
           "common_period": {"scenario": "C", "metrics": {"start": "2026-11-05 10:31:05", "end": "2026-11-06 09:00:00",
                             "rows": [{"machine_id": "L", "machine_name": "Long", "downtime": 620.0},
                                      {"machine_id": "S", "machine_name": "Short", "downtime": 500.0}]}}}
    text = ab.comparison_answer(rows, raw, "Compare downtime of Long and Short", lambda m: m,
                                {"start_date": "2023-01-12", "end_date": "2026-11-06"})
    assert text.startswith("Over the period every machine recorded (2026-11-05 10:31 to 2026-11-06 09:00): "
                           "**Long** has the most downtime")
    assert "from 2023-01-12 to 2026-11-06" in text            # the requested period is kept and named
    assert "Over the full requested period the totals are" in text and "|" not in ab.split_details(text)[0]


def test_shift_headline_table_and_scope_agree():
    # The headline used the common-day value (1.12%) while the table showed all recorded days
    # (0.80%). The main table now shows the headline's scope; the all-recorded view is in the details.
    data = {"machine_id": "MID", "machine_name": "M", "metric": "oee", "value_key": "oee", "comparable": False,
            "start_date": "2025-04-01", "end_date": "2025-04-13",
            "shifts": [{"shift": "A", "oee": 0.0, "covered": 8}, {"shift": "B", "oee": 0.80, "covered": 7}],
            "common_days": {"days": ["2025-04-01", "2025-04-12"], "day_count": 5,
                            "shifts": [{"shift": "A", "oee": 0.0}, {"shift": "B", "oee": 1.12}]}}
    text = ab.shift_answer(data, {"warnings": []}, "Which shift has the best OEE?", lambda m: m)
    main, details = ab.split_details(text)
    assert "**Shift B has the highest OEE on M**: **1.12%**" in main
    assert "Across the shifts, OEE was shift A 0.00% and shift B 1.12%." in main and "0.80%" not in main
    assert "0.80%" in details and "All recorded shift occurrences" in details


def test_chart_bucketing_keeps_totals_and_gaps():
    import pandas as pd
    from dashboard.charts import _fig_production_bucketed, default_granularity
    assert [default_granularity(n) for n in (7, 60, 400, 1395)] == ["day", "week", "month", "quarter"]
    rows = [{"date": f"2025-01-{d:02d}", "shift": "A", "production": (None if d in (10, 11) else d), "state": "x"}
            for d in range(1, 29)] + [{"date": "2025-03-05", "shift": "A", "production": 4, "state": "x"}]
    fig = _fig_production_bucketed(pd.DataFrame(rows), "month")
    ys = list(fig.data[0].y)
    assert sum(v for v in ys if v == v and v is not None) == sum(r["production"] or 0 for r in rows)
    assert any(v is None or v != v for v in ys)          # February: no record -> a gap, not zero


def test_erp_answer_summarises_instead_of_listing_rows():
    tasks = [{"order": f"O{i % 3}", "machine_id": "MID", "status": s, "planned_quantity": 2,
              "produced_quantity": q, "operation_sequence": 10 * i}
             for i, (s, q) in enumerate([("Completed", 5), ("In Progress", 0), ("Not Started", 0),
                                         ("Completed", 1), ("Completed", 3)])]
    text = ab.erp_tasks_answer({"tasks": tasks}, {}, "Show planned and actual production quantities", lambda m: "VC-1")
    main, details = ab.split_details(text)
    # plan-vs-actual questions lead with the figures (2026-11-16); the status breakdown and counting rule are details
    assert main.startswith("**VC-1:** 5 task(s); produced **9** against **10** planned (**90.0%**).")
    assert "2 of 5 task(s) with a planned quantity reached or exceeded it" in details
    assert main.count("\n") < 8                               # a summary, not a row dump
