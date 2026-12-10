"""Charts/tables exist wherever the data supports them (and the section is hidden otherwise); AI wording may not add
targets, causes or judgements the data does not contain."""
from unittest.mock import patch

from dashboard import charts, ui
from llm import answer_builder as ab
from llm import assistant
from llm.claim_guard import unsupported_claims
from llm.humanize import verify

STAR_REJECTION = {
    "machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-12", "end_date": "2026-11-12", "total_production": 685,
    "total_rejection": 74, "total_good": 611, "good_rate": 89.2, "rejection_rate": 10.8,
    "production_denominator_status": "SUCCESS", "production_count_complete": True,
    "by_reason": [{"reason": "OD oversize", "description": "OD oversize", "quantity": 40, "entries": 9},
                  {"reason": "Quality issue", "description": "ID - inch issue", "quantity": 34, "entries": 7}],
    "unmatched_reason_quantity": 0,
}
TREND = {"metric": "oee", "unit": "%", "granularity": "day", "start_date": "2026-11-02", "end_date": "2026-11-03",
         "machines": [{"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "series": [
             {"period": "2026-11-02", "start": "2026-11-02", "end": "2026-11-02", "value": 43.4, "state": "SUCCESS"},
             {"period": "2026-11-03", "start": "2026-11-03", "end": "2026-11-03", "value": None, "state": "NO_DATA"}]}]}
INVESTIGATION = {"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "time_breakdown": [
    {"state": "Running", "status_code": "11", "hours": 85.05, "share_of_period_pct": 50.6},
    {"state": "Alarm", "status_code": "13", "hours": 5.36, "share_of_period_pct": 3.2}]}
ALARMS = {"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "counting_unit": "records", "events": [{"alarm_code": "465"}],
          "by_code": [{"alarm_code": "465", "description": "READ ID DATA FAILED", "count": 66, "episodes": 66}]}
PLANT_DOWNTIME = {"machines": [{"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "downtime_minutes": 120.0,
                                "reasons": ["Setting"], "state": "SUCCESS", "coverage": "complete"}],
                  "coverage": {"requested": 1, "succeeded": 1}, "total_downtime_minutes": 120.0}


def _ok(data):
    return {"status": "success", "state": "SUCCESS", "data": data}


def test_every_previously_missing_analysis_now_has_its_chart_and_table():
    for fn, data in [("get_machine_rejection", STAR_REJECTION),
                     ("investigate_machine_performance", INVESTIGATION), ("get_machine_alarm_history", ALARMS)]:
        assert charts.get_chart_figure(fn, _ok(data)) is not None, fn
        table = charts.build_detail_table(fn, _ok(data))
        assert table is not None and not table.empty, fn
    assert not charts.build_detail_table("get_downtime_analytics", _ok(PLANT_DOWNTIME)).empty


def test_trend_gap_is_not_drawn_as_zero():
    series = TREND["machines"][0]["series"] + [
        {"period": "2026-11-04", "start": "2026-11-04", "end": "2026-11-04", "value": 46.8, "state": "SUCCESS"}]
    trend = dict(TREND, machines=[dict(TREND["machines"][0], series=series)])
    fig = charts.get_chart_figure("get_metric_trend", _ok(trend))
    assert list(fig.data[0].y) == [43.4, None, 46.8]


def test_trend_period_words_do_not_set_the_step():
    from llm.function_selector import _trend_request
    assert _trend_request("show the oee trend of hmc-2 last week")["granularity"] == "day"
    assert _trend_request("downtime trend over the past 3 months")["granularity"] == "day"
    assert _trend_request("weekly oee trend last month")["granularity"] == "week"
    assert _trend_request("monthly production trend this year")["granularity"] == "month"


def test_single_period_trend_has_table_but_no_line_chart():
    one = dict(TREND, machines=[dict(TREND["machines"][0], series=TREND["machines"][0]["series"][:1])])
    assert charts.get_chart_figure("get_metric_trend", _ok(one)) is None
    assert ui._results_available("get_metric_trend", _ok(one))


def test_rejection_without_reasons_charts_good_vs_rejected():
    fig = charts.get_chart_figure("get_machine_rejection", _ok(dict(STAR_REJECTION, by_reason=[])))
    assert list(fig.data[0].x) == ["Good", "Rejected"] and list(fig.data[0].y) == [611, 74]


def test_results_section_only_when_it_has_content():
    single_status = [{"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "state": "WORKING"}]
    assert not ui._results_available("get_current_machine_status", _ok(single_status))
    assert ui._results_available("get_current_machine_status", _ok(single_status * 2))
    coverage = {"machines": [{"machine_id": "_FACTORY00001D01M13", "machine_name": "HMC -2", "has_records": True,
                              "first_record": "2023-01-12", "last_record": "2026-11-13"}]}
    assert ui._chart_and_table("get_data_coverage", _ok(coverage))[0] is False      # table only, no empty chart tab
    assert ui._results_available("get_data_coverage", _ok(coverage))


def test_machine_rejection_answer_uses_recorded_values_only():
    text = ab.machine_rejection_answer(STAR_REJECTION, {}, "what is the rejection rate of nova yesterday", "NOVA")
    assert "rejection rate for NOVA on 2026-11-12 was 10.80%" in text and "74 of 685" in text
    assert "OD oversize (40)" in text and "611 good parts" in text
    assert not unsupported_claims(text, "")


def test_claim_guard_rejects_the_observed_star_reply():
    source = ab.machine_rejection_answer(STAR_REJECTION, {}, "rejection rate of nova yesterday", "NOVA")
    reply = ("Yesterday NOVA produced 685 units, with 74 rejected, giving a rejection rate of 10.80%. This is higher "
             "than the typical target for this line and points to a potential issue with tooling wear.")
    assert {"typical", "target", "potential", "tooling", "wear"} <= set(unsupported_claims(reply, source))
    assert "claims not in the verified answer" in verify(reply, source)


def test_claim_guard_allows_words_the_data_contains_and_month_may():
    assert unsupported_claims("Performance is 0% because no standard cycle time exists.",
                              "Performance is 0% because FactoryDB has no usable standard cycle time") == []
    assert unsupported_claims("Production in May 2026 was 4,922 parts.", "4922") == []
    assert unsupported_claims("Rejections may rise.", "") == ["may"]


def test_multi_answer_with_invented_cause_falls_back_to_recorded_values():
    calls = [("get_machine_rejection", {"machine_id": "_FACTORY00001D01M13"}, _ok(STAR_REJECTION))]
    reply = "NOVA rejected 74 parts, likely due to tooling wear.\nRecommendation: Check the tooling."
    with patch.object(assistant, "ask_llm", return_value=reply):
        text, recs = assistant.generate_multi_response(calls, "rejections of nova")
    assert "tooling" not in text.lower() and recs == []
    assert "74" in text
