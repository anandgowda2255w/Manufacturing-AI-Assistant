"""Regression coverage for the six reported chatbot requests (routing/formatting only)."""
from unittest.mock import patch

from llm import assistant, date_resolver, function_selector


DB = {"min_date": "2024-01-01", "max_date": "2026-10-29",
      "reference_date": "2026-10-30", "timezone": "Asia/Kolkata"}


def test_creation_date_request_keeps_verified_unavailable_axis():
    with patch.object(function_selector, "extract_machine_mentions", return_value=[]):
        selected = function_selector._specialized_tool_selection(
            "Show the production orders created between 20-05-2025 and 27-05-2025.")
    assert selected["function"] == "get_production_order_progress"
    assert selected["arguments"]["date_basis"] == "order_created"
    args = assistant._resolve_dates_from_query(
        "Show the production orders created between 20-05-2025 and 27-05-2025.", selected["arguments"], DB)
    assert (args["start_date"], args["end_date"]) == ("2025-05-20", "2025-05-27")


def test_highest_shift_question_uses_configured_production_screen_and_period():
    query = ("Which shift recorded the highest production for machine "
             "_FACTORY00001D01M01 from 20-05-2025 to 27-05-2025?")
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M01"]):
        selected = assistant._specialized_tool_selection(query)
    assert selected["function"] == "get_machine_production_summary"
    assert selected["arguments"] == {"machine_id": "_FACTORY00001D01M01",
                                      "calculation_method": "production_screen"}
    args = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (args["start_date"], args["end_date"]) == ("2025-05-20", "2025-05-27")


def test_setup_history_routes_to_verified_setup_summary_without_detail_claims():
    query = ("Show the setup history of machine _FACTORY00001D01M01 "
             "from 20-05-2025 to 27-05-2025.")
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M01"]):
        selected = function_selector._specialized_tool_selection(query)
    assert selected["function"] == "get_machine_setup_time"
    assert selected["arguments"]["machine_id"] == "_FACTORY00001D01M01"
    args = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (args["start_date"], args["end_date"]) == ("2025-05-20", "2025-05-27")

    answer, _ = assistant.generate_response("get_machine_setup_time", args, {
        "status": "success", "state": "SUCCESS", "data": {
            "machine_id": "_FACTORY00001D01M01", "actual_setup_seconds": 600,
            "setup_event_count": None,
            "setup_event_count_status": {"status": "UNSUPPORTED"}}, "warnings": []}, query)
    assert "spent 00:10:00 in setup" in answer
    assert "not the individual setup start and end times" in answer


def test_latest_orders_and_creation_dates_keep_their_distinct_supported_behavior():
    with patch.object(function_selector, "extract_machine_mentions", return_value=[]):
        latest = assistant._specialized_tool_selection("Show the latest production orders available to me")
    assert latest["function"] == "get_production_order_progress"
    assert latest["arguments"]["latest"] is True
    created = function_selector.select_function(
        "Show production orders created between 20-05-2025 and 27-05-2025")
    assert created["arguments"]["date_basis"] == "order_created"


def test_complete_rejection_scope_is_deterministically_routed_and_preserved():
    query = ("What is the rejection rate of machine _FACTORY00001D01M01 "
             "for the complete dataset?")
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M01"]):
        selected = assistant._specialized_tool_selection(query)
    assert selected["function"] == "get_machine_rejection"
    assert selected["arguments"]["machine_id"] == "_FACTORY00001D01M01"
    args = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (args["start_date"], args["end_date"]) == (DB["min_date"], DB["max_date"])
    assert date_resolver.resolve_date_range("complete production history", DB["min_date"], DB["max_date"]).resolution_type == "complete_dataset"
    assert date_resolver.resolve_date_range("all recorded production", DB["min_date"], DB["max_date"]).resolution_type == "complete_dataset"


def test_complete_multi_machine_production_comparison_uses_one_scope_and_deterministic_winner():
    query = ("Compare the total production of machines _FACTORY00001D01M01 and "
             "_FACTORY00001D01M02 for the complete dataset.")
    with patch.object(function_selector, "extract_machine_mentions",
                      return_value=["_FACTORY00001D01M01", "_FACTORY00001D01M02"]):
        selected = assistant._specialized_tool_selection(query)
    assert selected["function"] == "get_production_summary"
    assert selected["arguments"]["machine_ids"] == ["_FACTORY00001D01M01", "_FACTORY00001D01M02"]
    args = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (args["start_date"], args["end_date"]) == (DB["min_date"], DB["max_date"])
    answer, _ = assistant.generate_response("get_production_summary", args, {
        "status": "success", "state": "SUCCESS", "data": {
            "start_date": DB["min_date"], "end_date": DB["max_date"],
            "machines": [
                {"machine_id": "_FACTORY00001D01M01", "total_production": 40},
                {"machine_id": "_FACTORY00001D01M02", "total_production": 53},
            ]}, "warnings": []}, query)
    assert "Highest recorded production: _FACTORY00001D01M02 (53 units)." in answer
    assert "Difference from the next machine: 13 units." in answer


def test_complete_multi_machine_comparison_with_partial_coverage_withholds_winner():
    query = "Compare total production of _FACTORY00001D01M13 and _FACTORY00001D01M16 for complete dataset"
    answer, _ = assistant.generate_response("get_production_summary", {}, {
        "status": "partial", "state": "PARTIAL", "data": {"machines": [
            {"machine_id": "_FACTORY00001D01M13", "total_production": 40},
            {"machine_id": "_FACTORY00001D01M16", "total_production": None},
        ]}, "excluded_machines": {"_FACTORY00001D01M16": "history incomplete"}, "warnings": []}, query)
    assert "comparison is incomplete" in answer
    assert "Highest recorded production" not in answer
    assert "_FACTORY00001D01M16: history incomplete" in answer


def test_multi_day_shift_summary_reports_lead_and_margin_only_on_complete_coverage():
    query = "Which shift recorded the highest production per shift?"
    args = {"start_date": "2025-05-20", "end_date": "2025-05-27"}
    result = {"status": "success", "state": "SUCCESS", "data": {
        "machine_id": "_FACTORY00001D01M13", "start_date": args["start_date"], "end_date": args["end_date"],
        "calculation_method": "production_screen",
        "total_production": 17,
        "shift_totals": [
            {"shift": "A", "production": 11, "covered_days": 8, "missing_days": 0},
            {"shift": "B", "production": 6, "covered_days": 8, "missing_days": 0}],
        "daily_data": [{"date": f"2025-05-{day:02d}"} for day in range(20, 28)]}, "warnings": []}
    answer, _ = assistant.generate_response("get_machine_production_summary", args, result, query)
    assert "Highest-production shift: A (11 units)." in answer
    assert "Next-highest shift: B (6 units); difference: 5 units." in answer


def test_incomplete_shift_coverage_does_not_establish_a_winner():
    answer, _ = assistant.generate_response("get_machine_production_summary", {}, {
        "status": "partial", "state": "PARTIAL", "data": {"machine_id": "_FACTORY00001D01M13",
            "calculation_method": "production_screen",
            "shift_totals": [{"shift": "A", "production": 11, "covered_days": 7, "missing_days": 1}],
            "daily_data": [{"date": "2025-05-20"}]}, "warnings": []},
        "Which shift recorded the highest production per shift?")
    assert "highest shift is not established" in answer
    assert "Highest-production shift:" not in answer
