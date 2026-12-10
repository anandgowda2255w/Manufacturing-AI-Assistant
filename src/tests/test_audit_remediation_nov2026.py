"""Regression tests for defects found by the 2026-11-04 end-to-end audit against the FactoryDB server.

Each test names the observed failure (scripts/e2e/results/baseline.json).
"""
from unittest.mock import patch

import pytest

from llm import assistant
from llm.conversation_context import (inherited_machine, is_date_word, period_comparison,
                                      period_only_followup)
from llm.machine_resolver import MachineResolver, find_machine_names

MACHINES = [{"machine_id": "_M01", "machine_name": "HMC -2"}, {"machine_id": "_M02", "machine_name": "NOVA-02(SR-32)"},
            {"machine_id": "_M06", "machine_name": "NOVA"}, {"machine_id": "_M04", "machine_name": "VC-9"},
            {"machine_id": "_M10", "machine_name": "VC-38"}, {"machine_id": "_M15", "machine_name": "DCMC-02"}]


# -- machine names (P05/S02: "NOVA-02" resolved to NOVA) ------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("Compare HMC-2, NOVA-02 and VC-9", ["_M01", "_M02", "_M04"]),
    ("show NOVA production", ["_M06"]),
    ("SR-32 downtime", ["_M02"]),
    ("nova-2 oee", ["_M02"]),
    ("NOVA02 alarms", ["_M02"]),
    ("VC-38 and VC-3", ["_M10"]),
    ("DCMC-2 setup", ["_M15"]),
])
def test_names_with_parenthetical_designation_and_leading_zeros(text, expected):
    assert find_machine_names(text, MACHINES) == expected


def test_name_variants_come_only_from_configured_name():
    assert MachineResolver.name_variants("NOVA-02(SR-32)") == ["NOVA-02(SR-32)", "NOVA-02", "SR-32"]
    assert MachineResolver.name_variants("VC-9") == ["VC-9"]


# -- numbers in LLM replies (D01: "28,238.42 minutes ... roughly 47 hours") -------------------------------
RAW = {"data": {"machine_id": "_M01", "total_downtime_minutes": 28238.42,
                "downtime_by_reason": [{"reason": "Others", "minutes": 27900.1}]}}


def test_wrong_unit_conversion_is_rejected():
    reply = "In March 2025, HMC-2 experienced 28,238.42 minutes of downtime, roughly 47 hours."
    assert assistant._ungrounded_reply_numbers(reply, RAW, {"start_date": "2025-03-01"}) == ["47"]


def test_correct_conversion_and_values_are_accepted():
    reply = "HMC-2 had 28,238.42 minutes (about 470.64 hours) of downtime; Others accounted for 27,900.1 minutes."
    assert assistant._ungrounded_reply_numbers(reply, RAW) == []


def test_duration_fields_reach_the_model_with_conversions():
    text = assistant._compact_scalar("total_downtime_minutes", 28238.42)
    assert "470.64 hours" in text and "28238.42 minutes" in text


def test_deterministic_answer_contains_backend_values():
    answer = assistant._deterministic_data_answer("get_machine_downtime", {"start_date": "2025-03-01",
                                                                          "end_date": "2025-03-31"}, RAW)
    assert "28238.42 minutes" in answer and "Others" in answer


# -- classifier override (A02/N03 classified OUT_OF_SCOPE) ------------------------------------------------
@pytest.mark.parametrize("q", ["Which machine had the highest alarm notifications in 2025?",
                               "Which shift performs best on VC-9 in January 2025?"])
def test_manufacturing_vocabulary_is_never_out_of_scope(q):
    assert assistant._has_manufacturing_vocabulary(q)


def test_plain_out_of_scope_stays_out_of_scope():
    with patch.object(assistant, "get_resolver") as r:
        r.return_value.find_in_text.return_value = []
        assert not assistant._has_manufacturing_vocabulary("What is the weather in Paris?")


# -- deterministic routing ---------------------------------------------------------------------------------
@pytest.fixture
def selector():
    from llm import function_selector as fs
    with patch.object(fs, "extract_machine_mentions", side_effect=lambda q, **k: find_machine_names(q, MACHINES)):
        yield fs


@pytest.mark.parametrize("q", ["Why is OEE low on HMC-2 in March 2025?",
                               "What is causing production losses on HMC-2 in March 2025?",
                               "Show me complete manufacturing performance for VC-9 in February 2025."])
def test_investigation_questions_route_to_investigation(selector, q):
    assert selector._specialized_tool_selection(q)["function"] == "investigate_machine_performance"


@pytest.mark.parametrize("q", ["Show VC-38 alarms for the complete dataset.",
                               "What are the most frequent alarm codes on VC-9 for the complete history?"])
def test_alarm_questions_for_one_machine_route_to_alarm_history(selector, q):
    assert selector._specialized_tool_selection(q)["function"] == "get_machine_alarm_history"


def test_best_shift_routes_to_per_shift_production(selector):
    sel = selector._specialized_tool_selection("Which shift performs best on VC-9 in January 2025?")
    assert sel["function"] == "get_machine_production_summary"


def test_planned_versus_actual_tasks_keep_order_join(selector):
    sel = selector._specialized_tool_selection("Show planned versus actual quantities for production tasks on HMC-2.")
    assert sel["function"] == "get_production_order_progress"
    assert not sel["arguments"].get("tasks_only")


# -- complete-history phrases (D02/R02 asked for dates) -----------------------------------------------------
@pytest.mark.parametrize("q", ["Show downtime by reason for VC-9 for the complete available history.",
                               "rejection by reason for all machines for the complete available history",
                               "OEE for the entire recorded period", "downtime for all time"])
def test_complete_history_phrases(q):
    import re
    from llm.date_resolver import COMPLETE_DATASET_PATTERNS
    assert any(re.search(p, q.lower()) for p in COMPLETE_DATASET_PATTERNS)


# -- tool arguments (N02: calculate_oee() got an unexpected keyword argument 'requested_metric') ------------
def test_display_only_arguments_never_reach_backend():
    from llm import tool_executor
    with patch.dict(tool_executor.FUNCTION_REGISTRY, {"calculate_oee": lambda machine_id, start_date, end_date:
                                                      {"status": "success", "got": (machine_id, start_date)}}):
        out = tool_executor.execute_tool("calculate_oee", {"machine_id": "_M04", "start_date": "2025-02-01",
                                                           "end_date": "2025-02-28", "requested_metric": "performance"})
    assert out == {"status": "success", "got": ("_M04", "2025-02-01")}


# -- multi-turn context (M05 'September' as machine, M06/M07 lost context) ---------------------------------
def _turn(fn, args, data=None, state="SUCCESS"):
    return {"role": "assistant", "content": "", "result": {"function_name": fn, "arguments": args,
                                                           "raw_data": {"state": state, "data": data or {}}}}


PROD = "get_machine_production_summary"


def test_month_name_is_not_a_machine():
    assert is_date_word("September") and is_date_word("last month") and not is_date_word("NOVA-02")


def test_period_only_followup_repeats_previous_analysis():
    history = [_turn(PROD, {"machine_id": "_M01", "start_date": "2025-10-01", "end_date": "2025-10-31",
                            "calculation_method": "production_screen"})]
    sel = period_only_followup("Show production for September 2025.", history, True, False)
    assert sel["function"] == PROD and sel["arguments"]["machine_id"] == "_M01"
    assert "start_date" not in sel["arguments"]
    assert period_only_followup("Show complete available history.", history, True, False)["function"] == PROD


def test_followup_with_other_metric_or_machine_or_plant_scope_is_independent():
    history = [_turn(PROD, {"machine_id": "_M01", "start_date": "2025-10-01", "end_date": "2025-10-31"})]
    assert period_only_followup("Show OEE for September 2025", history, True, False) is None
    assert period_only_followup("Show production of VC-9 for September 2025", history, True, True) is None
    assert period_only_followup("Show plant production for September 2025", history, True, False) is None
    assert period_only_followup("Show production for September 2025", [], True, False) is None


def test_machine_is_inherited_only_for_same_metric_without_a_named_machine():
    history = [_turn(PROD, {"machine_id": "_M01"})]
    assert inherited_machine(PROD, "production for September 2025", history, False) == "_M01"
    assert inherited_machine("calculate_oee", "OEE for September 2025", history, False) is None
    assert inherited_machine(PROD, "production of VC-9", history, True) is None


def test_multi_machine_sequence_does_not_inherit():
    history = [_turn(PROD, {"machine_id": "_M01"}), _turn("calculate_oee", {"machine_id": "_M04"})]
    # "Show NOVA-02 downtime" names a machine -> nothing inherited
    assert inherited_machine("get_machine_downtime", "Show NOVA-02 downtime", history, True) is None


def test_compare_both_periods_uses_the_two_stored_results():
    history = [_turn(PROD, {"machine_id": "_M01", "start_date": "2025-10-01", "end_date": "2025-10-31"},
                     {"total_production": 265}),
               _turn(PROD, {"machine_id": "_M01", "start_date": "2025-09-01", "end_date": "2025-09-30"},
                     {"total_production": 300})]
    cmp = period_comparison("Compare both periods.", history)
    assert cmp["rows"] == [{"metric": "total_production", "period_1": 265, "period_2": 300, "difference": 35}]
    reply = assistant._period_comparison_response(cmp)["reply"]
    assert "265" in reply and "300" in reply and "+35" in reply


def test_compare_needs_same_scope_and_different_periods():
    a = _turn(PROD, {"machine_id": "_M01", "start_date": "2025-10-01", "end_date": "2025-10-31"}, {"total_production": 1})
    b = _turn(PROD, {"machine_id": "_M04", "start_date": "2025-09-01", "end_date": "2025-09-30"}, {"total_production": 2})
    assert period_comparison("Compare both periods", [a, b]) is None
    assert period_comparison("Compare both periods", [a, a]) is None


def test_plain_oee_question_is_left_to_the_router(selector):
    # Design S5-01: the LLM Router owns OEE routing; only why/investigation wording is deterministic.
    assert selector._specialized_tool_selection("Show availability, performance and quality for VC-9") is None


def test_why_oee_low_still_routes_to_investigation(selector):
    assert selector._specialized_tool_selection("Why is OEE low on HMC-2?")["function"] == \
        "investigate_machine_performance"


def test_explicit_year_wins_over_relative_month():
    from llm.date_resolver import resolve_dates
    got = resolve_dates("What was the idle time of VC-9 last March (2025)?", "2023-01-12", "2026-06-25",
                        reference_date="2026-11-04")
    assert got == {"start_date": "2025-03-01", "end_date": "2025-03-31"}


@pytest.mark.parametrize("q", ["idle time of VC-9 March 2025", "HMC-2 March 2025 downtime", "VC9 March 2025"])
def test_machine_name_digit_is_not_a_day(q):
    from llm.date_resolver import resolve_dates
    assert resolve_dates(q, "2023-01-12", "2026-06-25", reference_date="2026-11-04") == \
        {"start_date": "2025-03-01", "end_date": "2025-03-31"}


def test_real_day_month_dates_still_parse():
    from llm.date_resolver import resolve_dates
    assert resolve_dates("downtime on 9 March 2025", "2023-01-12", "2026-06-25", reference_date="2026-11-04") == \
        {"start_date": "2025-03-09", "end_date": "2025-03-09"}


def test_placeholder_period_asks_for_dates_and_open_start_range():
    from llm import analytics_patterns
    from llm.assistant import _open_start_range
    none = lambda q, allow_fallback_span=False: []
    sel = analytics_patterns.select("Show orders imported between two dates.", none)
    assert sel["deterministic"] == "placeholder_period" and sel["arguments"]["erp"] is True
    sel = analytics_patterns.select("Show OEE for a period where production count is zero.", none)
    assert sel["deterministic"] == "placeholder_period" and sel["arguments"]["metric"] == "oee"
    sel = analytics_patterns.select("Show all available records before 1 October 2026.", none)
    assert sel["function"] == "compare_machine_analytics"
    rng = {"min_date": "2023-01-12", "max_date": "2026-11-05"}
    assert _open_start_range("Show all available records before 1 October 2026.", rng) == {
        "start_date": "2023-01-12", "end_date": "2026-09-30"}
    assert _open_start_range("OEE until 2026-03-31", rng)["end_date"] == "2026-03-31"
    assert _open_start_range("production from 1 March 2026 up to 31 March 2026", rng) is None
    assert _open_start_range("downtime before 1 January 2020", rng) is None
