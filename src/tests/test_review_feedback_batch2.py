"""Second review batch (2026-11-13): simulated-data notice, build label, off-topic follow-ups, fixed
clarifications, utilisation metrics, follow-up context and method notes."""
from unittest.mock import patch

from llm import answer_builder as ab
from llm import conversation_context as cc

OEE_TURN = [{"role": "user", "content": "x"},
            {"role": "assistant", "content": "x", "result": {"function_name": "calculate_oee", "arguments": {
                "machine_id": "M1", "start_date": "2026-11-12", "end_date": "2026-11-12"}}}]


def test_simulated_notice_follows_the_env_setting(monkeypatch):
    from dashboard import data_source
    monkeypatch.setenv("MFGAI_DATA_SOURCE", "simulated")
    assert data_source.is_simulated() and "Simulated" in data_source.data_source_label()
    monkeypatch.setenv("MFGAI_DATA_SOURCE", "")
    assert not data_source.is_simulated()


def test_build_label_is_derived_from_the_source_files():
    from dashboard.build_info import build_info, build_label
    info = build_info()
    assert len(info["build"]) == 8 and info["date"] and build_label().startswith(f"Build {info['build']}")


def test_off_topic_question_with_a_date_is_not_a_period_followup():
    assert cc.period_only_followup("What is the weather in Bengaluru today?", OEE_TURN, True, False) is None
    assert cc.period_only_followup("and for last week?", OEE_TURN, True, False)["function"] == "calculate_oee"


def test_clarification_lists_supported_measures_from_the_schemas():
    from llm.assistant import _machine_function_for_query, _metric_clarification
    text = _metric_clarification()
    assert text.startswith("Which measure do you mean?") and "OEE" in text and "temperature" not in text
    assert _machine_function_for_query("show me the alarms") == "get_machine_alarm_history"
    assert _machine_function_for_query("how is it going") is None


def test_utilisation_metrics_are_recognised_and_answered():
    from analytics.analytics_engine import _RANKING_METRICS
    from llm.analytics_patterns import metrics_in
    assert {"utilization", "effective_utilization", "capacity_utilization"} <= _RANKING_METRICS
    assert metrics_in("effective utilization of HMC-2")[0] == "effective_utilization"
    assert "utilization" not in metrics_in("capacity utilization of HMC-2")
    text = ab.oee_answer({"start_date": "2026-11-12", "end_date": "2026-11-12", "utilization": 51.43,
                          "effective_utilization": 39.53, "capacity_utilization": 69.69}, {}, "", "HMC-2",
                         "effective_utilization")
    assert "Effective utilization of HMC-2** on 2026-11-12 was **39.53%" in text and "69.69%" in text


def test_followups_keep_machine_period_and_metric():
    day = cc.relative_period_followup("What about the day before?", OEE_TURN, False)
    assert day["arguments"] == {"machine_id": "M1", "start_date": "2026-11-11", "end_date": "2026-11-11"}
    shift = cc.shift_split_followup("Show the same result shift-wise", OEE_TURN, False)
    assert shift["function"] == "get_shift_analytics" and shift["arguments"]["metric"] == "oee"
    switch = cc.metric_switch_followup("and the downtime?", OEE_TURN, False, False)
    assert switch["function"] == "get_machine_downtime" and switch["arguments"]["start_date"] == "2026-11-12"
    month = cc._shifted_period("2026-10-01", "2026-10-31", "month", -1)
    assert [d.isoformat() for d in month] == ["2026-09-01", "2026-09-30"]


def test_answers_say_which_factory_data_method_they_used():
    text = ab.machine_rejection_answer({"start_date": "2026-11-12", "end_date": "2026-11-12", "total_production": 695,
                                        "total_rejection": 70, "total_good": 625, "rejection_rate": 10.07,
                                        "by_reason": []}, {}, "rejections", "HMC-2")
    assert "reading taken exactly at midnight" in text and "Production screen" not in text
    down = ab.downtime_answer({"machine_name": "HMC-2", "start_date": "2026-11-12", "end_date": "2026-11-12",
                               "total_downtime_minutes": 684.0, "downtime_by_reason": [
                                   {"reason": "Setting Time(M2)", "minutes": 258.0}]}, {}, "downtime", str)
    # no setup-time note under a "Setting Time" downtime reason (setup time IS that reason, code 2)
    assert "Setting Time(M2)" in down and "Setup time is" not in down and "GetTotalDowntimeWithCode" not in down
