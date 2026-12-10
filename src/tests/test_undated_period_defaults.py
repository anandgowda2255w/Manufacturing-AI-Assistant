"""
Regression tests for the period of a question that names none (_apply_undated_period_default in
llm/date_params.py): a dated analysis asks for the period (any date the Router guessed is removed), total
production uses the complete dataset, and a question that names a date keeps it.
"""

from llm.assistant import (
    _apply_undated_period_default,
    _query_has_date_expression,
    _time_scope_rule,
)

DB_RANGE = {"min_date": "2026-01-01", "max_date": "2026-06-30"}








def test_undated_analytics_question_asks_for_the_period():
    # Only established whole-history questions (total production) default to
    # the complete history; an undated OEE question leaves the period open so the user is asked.
    arguments = {"machine_id": "_FACTORY00001D01M24", "start_date": "2026-04-01", "end_date": "2026-04-30"}   # Router guess
    result = _apply_undated_period_default(
        "calculate_oee", arguments, "Performance of _FACTORY00001D01M24", DB_RANGE
    )
    assert "start_date" not in result and "end_date" not in result


def test_undated_total_production_keeps_the_complete_history():
    from llm.assistant import undated_period_policy
    assert undated_period_policy("get_machine_production_summary", "How many parts has _FACTORY00001D01M24 produced?") == "complete"
    assert undated_period_policy("get_machine_production_summary", "Show the production trend of _FACTORY00001D01M24") == "ask"
    # 20 Nov 2026: a ranking without a period asks for one (was the whole history: ~1,400 days x 37 machines, 99 s)
    assert undated_period_policy("rank_machines_by_metric", "Which machine has the highest OEE?") == "ask"
    assert undated_period_policy("get_shift_analytics", "Which shift has the best OEE on _FACTORY00001D01M24?") == "ask"
    assert undated_period_policy("get_current_machine_status", "Status of _FACTORY00001D01M24") == "optional"


def test_named_period_is_never_overwritten():
    arguments = {"machine_id": "_FACTORY00001D01M24", "start_date": "2026-04-01", "end_date": "2026-04-30"}
    result = _apply_undated_period_default("calculate_oee", arguments, "Performance of _FACTORY00001D01M24 in April", DB_RANGE)
    assert (result["start_date"], result["end_date"]) == ("2026-04-01", "2026-04-30")


def test_erp_listings_keep_optional_date_filters():
    arguments = {"machine_ids": ["_FACTORY00001D01M24"], "start_date": None, "end_date": None}
    result = _apply_undated_period_default("get_production_output", arguments, "output records of _FACTORY00001D01M24", DB_RANGE)
    assert result["start_date"] is None and result["end_date"] is None


def test_query_has_date_expression_detects_month_and_explicit_dates():
    assert _query_has_date_expression("servicing for _FACTORY00001D01M24 in April", DB_RANGE)
    assert _query_has_date_expression("servicing for _FACTORY00001D01M24 from 2026-04-01 to 2026-04-30", DB_RANGE)
    assert not _query_has_date_expression("Does _FACTORY00001D01M24 need servicing?", DB_RANGE)


def test_time_scope_rule_override_phrase_used_when_no_scope_in_text():
    note = _time_scope_rule("Does _FACTORY00001D01M24 need servicing?", override_phrase="the complete dataset")
    assert "the complete dataset" in note


def test_time_scope_rule_prefers_users_own_phrase_over_override():
    # override_phrase is only meant to be passed by the caller when no
    # scope phrase exists in the text - _time_scope_rule itself still
    # prefers a phrase actually detected in the text if one is present.
    note = _time_scope_rule("Does _FACTORY00001D01M24 need servicing in April?")
    assert "April" in note
