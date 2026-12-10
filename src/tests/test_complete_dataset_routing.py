import pytest
from unittest.mock import patch
from datetime import date

from llm import assistant
from llm.date_resolver import resolve_dates


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)



DB_RANGE = {"min_date": "2023-01-12", "max_date": "2026-06-25"}


def _run_fresh(query, function, arguments, pending_state=None, db_range=None, state_selection=None):
    captured = {}
    selection = {"intent": "manufacturing", "function": function, "arguments": arguments}

    def execute(name, args, *unused, **kwargs):
        captured["function"] = name
        captured["arguments"] = dict(args)
        return {"intent": "manufacturing", "needs_params": False, "pending_state": None,
                "function_name": name, "arguments": args, "reply": "executed", "error": False}

    with (patch.object(assistant, "_unauthenticated_pipeline_allowed", return_value=True),
          patch.object(assistant, "classify_query", return_value={
              "intent": "manufacturing", "query_class": "MANUFACTURING_ANALYTICS"}),
          patch.object(assistant, "get_db_date_range", return_value=db_range or DB_RANGE),
          patch.object(assistant, "get_machine_db_date_range", return_value=db_range or DB_RANGE),
          patch.object(assistant, "_application_reference_date", return_value=date(2026, 10, 28)),
          patch.object(assistant, "_current_state_selection", return_value=state_selection),
          patch.object(assistant, "select_function", return_value=selection),
          patch.object(assistant, "extract_machine_mentions", return_value=["VC-9"]),
          patch.object(assistant, "_resolve_machine_params", side_effect=lambda f, a, q, user_id=None: (dict(a), None)),
          patch.object(assistant, "_validate_machine_existence", return_value=None),
          patch.object(assistant, "_validate_machine_authorization", return_value=None),
          patch.object(assistant, "_execute_and_respond", side_effect=execute)):
        response = assistant.process_query(query, pending_state=pending_state)
    return response, captured


def test_complete_dataset_variants_resolve_to_actual_database_boundaries():
    for phrase in ("complete dataset", "complete data", "entire dataset", "whole dataset",
                   "full dataset", "entire history", "all records"):
        assert resolve_dates(f"OEE for {phrase}", DB_RANGE["min_date"], DB_RANGE["max_date"]) == {
            "start_date": DB_RANGE["min_date"], "end_date": DB_RANGE["max_date"]}


def test_explicit_dates_take_precedence_over_complete_dataset_modifier():
    assert resolve_dates("OEE from April 2025 to May 2025 for complete dataset",
                         DB_RANGE["min_date"], DB_RANGE["max_date"]) == {
        "start_date": "2025-04-01", "end_date": "2025-05-31"}


def test_machine_complete_dataset_uses_machine_specific_bounds():
    response, captured = _run_fresh(
        "What is the OEE of VC-9 for complete dataset?", "calculate_oee",
        {"machine_id": "VC-9", "start_date": None, "end_date": None},
        db_range={"min_date": "2024-03-01", "max_date": "2025-08-10"})
    assert response["needs_params"] is False
    assert captured["arguments"]["start_date"] == "2024-03-01"
    assert captured["arguments"]["end_date"] == "2025-08-10"


def test_complete_dataset_executes_production_screen_without_method_or_date_prompt():
    response, captured = _run_fresh(
        "What is the production of VC-9 for complete dataset?", "get_machine_production_summary",
        {"machine_id": "VC-9", "start_date": None, "end_date": None})
    assert response["needs_params"] is False and response["pending_state"] is None
    assert captured["arguments"] == {"machine_id": "VC-9", "start_date": "2023-01-12",
                                     "end_date": "2026-06-25", "calculation_method": "production_screen"}


def test_complete_dataset_executes_oee_downtime_and_rejection_without_date_prompt():
    cases = (
        ("What is the OEE of VC-9 for complete dataset?", "calculate_oee"),
        ("What is the downtime of VC-9 for complete dataset?", "get_machine_downtime"),
        ("What is the rejection of VC-9 for complete dataset?", "get_machine_rejection"),
    )
    for query, function in cases:
        response, captured = _run_fresh(query, function,
                                       {"machine_id": "VC-9", "start_date": None, "end_date": None})
        assert response["needs_params"] is False and response["pending_state"] is None
        assert captured["arguments"]["start_date"] == "2023-01-12"
        assert captured["arguments"]["end_date"] == "2026-06-25"


def test_new_complete_dataset_request_discards_stale_pending_machine_and_dates():
    stale = {"function": "calculate_oee", "arguments": {
        "machine_id": "OLD-MACHINE", "start_date": None, "end_date": None}}
    response, captured = _run_fresh(
        "What is the downtime of VC-9 for complete dataset?", "get_machine_downtime",
        {"machine_id": "VC-9", "start_date": None, "end_date": None}, pending_state=stale)
    assert response["function_name"] == "get_machine_downtime"
    assert captured["arguments"]["machine_id"] == "VC-9"


def test_custom_range_without_dates_keeps_date_prompt_and_discards_router_guesses():
    response, captured = _run_fresh(
        "Production of VC-9 for a custom date range", "get_machine_production_summary",
        {"machine_id": "VC-9", "start_date": "2024-01-01", "end_date": "2024-01-31"})
    assert response["needs_params"] is True and response["needs_dates"] is True
    assert response["pending_state"]["arguments"].get("start_date") is None
    assert captured == {}

    one_date, one_date_call = _run_fresh(
        "Production of VC-9 for a custom date range starting 2024-01-15",
        "get_machine_production_summary",
        {"machine_id": "VC-9", "start_date": None, "end_date": None})
    assert one_date["needs_params"] is True and one_date["needs_dates"] is True
    assert one_date["pending_state"]["arguments"]["start_date"] == "2024-01-15"
    assert one_date["pending_state"]["arguments"].get("end_date") is None
    assert one_date_call == {}


def test_explicit_dates_execute_directly_and_invalid_order_does_not_execute():
    response, captured = _run_fresh(
        "OEE of VC-9 from 2024-02-01 to 2024-02-29", "calculate_oee",
        {"machine_id": "VC-9", "start_date": None, "end_date": None})
    assert response["needs_params"] is False
    assert captured["arguments"]["start_date"] == "2024-02-01"
    assert captured["arguments"]["end_date"] == "2024-02-29"

    invalid, invalid_call = _run_fresh(
        "OEE of VC-9 from May to April", "calculate_oee",
        {"machine_id": "VC-9", "start_date": None, "end_date": None})
    assert invalid["error"] is True and invalid_call == {}


def test_explicit_multi_month_dates_reach_analytics_without_truncation():
    response, captured = _run_fresh(
        "What is the OEE of VC-9 from April 2025 to May 2025", "calculate_oee",
        {"machine_id": "VC-9", "start_date": "2025-04-01", "end_date": "2025-04-30"})
    assert response["needs_params"] is False
    assert captured["arguments"]["start_date"] == "2025-04-01"
    assert captured["arguments"]["end_date"] == "2025-05-31"


def test_current_query_dates_override_stale_dates_and_incomplete_ranges_prompt_once():
    db = {**DB_RANGE, "reference_date": "2026-10-28", "timezone": "Asia/Kolkata"}
    cleared = assistant._resolve_dates_from_query(
        "OEE of VC-9", {"start_date": "2024-01-01", "end_date": "2024-02-01"}, db)
    assert "start_date" not in cleared and "end_date" not in cleared

    start_only = assistant._resolve_dates_from_query(
        "OEE of VC-9 from January 2, 2026", {"start_date": None, "end_date": "2026-10-01"}, db)
    assert start_only == {"start_date": "2026-01-02"}

    end_only = assistant._resolve_dates_from_query(
        "OEE of VC-9 until January 10, 2026", {"start_date": "2026-01-01", "end_date": None}, db)
    assert end_only == {"end_date": "2026-01-10"}


def test_future_date_returns_date_controls_without_executing_analytics():
    response, captured = _run_fresh(
        "OEE of VC-9 on January 2, 2027", "calculate_oee",
        {"machine_id": "VC-9", "start_date": None, "end_date": None})
    assert response["needs_params"] is True and response["needs_dates"] is True
    assert "future dates" in response["reply"].lower()
    assert captured == {}


def test_current_status_does_not_require_historical_date_range():
    selection = {"intent": "manufacturing", "function": "get_current_machine_status",
                 "arguments": {"machine_id": "VC-9"}}
    response, captured = _run_fresh(
        "What is the current status of VC-9?", "get_current_machine_status",
        {"machine_id": "VC-9"}, db_range={"min_date": None, "max_date": None},
        state_selection=selection)
    assert response["needs_params"] is False
    assert captured["arguments"] == {"machine_id": "VC-9"}


def test_entire_month_followup_expands_the_pending_month_without_changing_metric_or_machine():
    pending_args = {"machine_id": "VC-9", "start_date": "2026-04-01", "end_date": "2026-04-12"}
    db = {**DB_RANGE, "reference_date": "2026-10-28", "timezone": "Asia/Kolkata"}
    resolved = assistant._resolve_dates_from_query("entire month", pending_args, db)
    assert resolved == {"machine_id": "VC-9", "start_date": "2026-04-01", "end_date": "2026-04-30"}

    captured = {}
    pending = {"function": "get_machine_setup_time", "arguments": pending_args}
    resolver = type("Resolver", (), {"id_from_name_or_id": lambda self, value: (None, [])})()
    with (patch.object(assistant, "_resolve_machine_params", side_effect=lambda f, a, q, user_id=None: (dict(a), None)),
          patch.object(assistant, "get_resolver", return_value=resolver),
          patch.object(assistant, "_validate_machine_existence", return_value=None),
          patch.object(assistant, "_validate_machine_authorization", return_value=None),
          patch.object(assistant, "_validate_params", return_value=None),
          patch.object(assistant, "_execute_and_respond",
                       side_effect=lambda fn, args, *a, **kw: captured.update(function=fn, arguments=dict(args)) or {"ok": True})):
        response = assistant._handle_pending_state_query("entire month", pending, None, db)
    assert response == {"ok": True}
    assert captured == {"function": "get_machine_setup_time", "arguments": {
        "machine_id": "VC-9", "start_date": "2026-04-01", "end_date": "2026-04-30"}}

