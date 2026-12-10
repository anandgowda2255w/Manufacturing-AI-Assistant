import pytest
"""Regression tests for session-scoped follow-up date inheritance."""

from unittest.mock import patch

import llm.assistant as assistant
from dashboard.chat_context import result_context_for_response


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


DB_RANGE = {
    "min_date": "2023-01-12",
    "max_date": "2026-06-25",
    "reference_date": "2026-06-25",
    "timezone": "Asia/Calcutta",
}
MACHINES = [
    "_FACTORY00001D01M01",
    "_FACTORY00001D01M10",
    "_FACTORY00001D01M12",
]


def _history(start="2025-05-20", end="2025-05-30"):
    return [
        {"role": "user", "content": "Compare production from 20-05-2025 to 30-05-2025."},
        {
            "role": "assistant",
            "content": "Comparison complete.",
            "result": {
                "function_name": "compare_machine_analytics",
                "arguments": {
                    "machine_ids": MACHINES,
                    "start_date": start,
                    "end_date": end,
                },
            },
        },
    ]


def _run_fresh_query(monkeypatch, query, selection, history):
    captured = {}
    monkeypatch.setattr(assistant, "_resolve_machine_params", lambda fn, args, q, user_id=None: (dict(args), None))
    monkeypatch.setattr(assistant, "_validate_machine_existence", lambda fn, args: None)
    monkeypatch.setattr(assistant, "_validate_machine_authorization", lambda fn, args, user_id: None)
    monkeypatch.setattr(assistant, "_apply_ranking_authorization_scope", lambda fn, args, user_id: dict(args))

    def execute(fn, args, *unused, **kwargs):
        captured.update(function_name=fn, arguments=dict(args))
        return {"function_name": fn, "arguments": dict(args)}

    monkeypatch.setattr(assistant, "_execute_and_respond", execute)
    response = assistant._handle_fresh_query(
        query, history, None, dict(DB_RANGE),
        selection_override=selection,
    )
    return response, captured


def _ranking_selection(start, end, machine_ids=MACHINES):
    return {
        "intent": "manufacturing",
        "function": "rank_machines_by_metric",
        "arguments": {
            "metric": "production",
            "order": "desc",
            "machine_ids": list(machine_ids),
            "start_date": start,
            "end_date": end,
        },
    }


def test_followup_inherits_machine_ids_and_previous_dates_and_beats_db_bounds(monkeypatch):
    query = "Which of these three machines has produced the most parts?"
    response, captured = _run_fresh_query(
        monkeypatch, query, _ranking_selection(DB_RANGE["min_date"], DB_RANGE["max_date"]), _history()
    )

    assert response["function_name"] == "rank_machines_by_metric"
    assert captured["arguments"] == {
        "metric": "production",
        "order": "desc",
        "machine_ids": MACHINES,
        "start_date": "2025-05-20",
        "end_date": "2025-05-30",
    }


def test_explicit_date_range_on_followup_overrides_previous_dates(monkeypatch):
    query = "Among these machines, which produced the most parts from 2025-06-01 to 2025-06-05?"
    response, captured = _run_fresh_query(
        monkeypatch, query, _ranking_selection(None, None), _history()
    )

    assert response["function_name"] == "rank_machines_by_metric"
    assert captured["arguments"]["machine_ids"] == MACHINES
    assert captured["arguments"]["start_date"] == "2025-06-01"
    assert captured["arguments"]["end_date"] == "2025-06-05"


def test_contextual_followup_without_valid_previous_date_pair_does_not_inherit_dates():
    history = _history(start=None, end=None)
    dates = assistant._contextual_date_range(
        "Which of these three machines has produced the most parts?", history, DB_RANGE
    )

    assert dates is None


def test_unrelated_new_query_does_not_inherit_prior_dates():
    query = "Which machine has produced the most parts?"
    args = assistant._resolve_dates_from_query(
        query,
        {"metric": "production", "order": "desc", "start_date": "2025-05-20", "end_date": "2025-05-30"},
        DB_RANGE,
    )

    assert "start_date" not in args
    assert "end_date" not in args
    assert assistant._contextual_date_range(query, _history(), DB_RANGE) is None


def test_missing_comparison_dates_remain_missing_without_previous_date_context(monkeypatch):
    query = "Compare production for these three machines."
    selection = {
        "intent": "manufacturing",
        "function": "compare_machine_analytics",
        "arguments": {
            "machine_ids": MACHINES,
            # Simulate incorrect Router output that copied coverage bounds.
            "start_date": DB_RANGE["min_date"],
            "end_date": DB_RANGE["max_date"],
        },
    }
    monkeypatch.setattr(assistant, "_resolve_machine_params", lambda fn, args, q, user_id=None: (dict(args), None))
    monkeypatch.setattr(assistant, "_validate_machine_existence", lambda fn, args: None)
    monkeypatch.setattr(assistant, "_validate_machine_authorization", lambda fn, args, user_id: None)
    monkeypatch.setattr(assistant, "_apply_ranking_authorization_scope", lambda fn, args, user_id: dict(args))

    response = assistant._handle_fresh_query(
        query, [], None, dict(DB_RANGE), selection_override=selection,
    )

    # No period in the question -> the user chooses it (the Router's guessed dates are not used).
    assert response.get("needs_dates")
    assert response["arguments"]["machine_ids"] == MACHINES
    assert not response["arguments"].get("start_date") and not response["arguments"].get("end_date")


def test_contextual_dates_are_only_taken_from_current_chat_history():
    query = "Which of these machines produced the most parts?"
    assert assistant._contextual_date_range(query, _history(), DB_RANGE) == {
        "start_date": "2025-05-20",
        "end_date": "2025-05-30",
    }
    assert assistant._contextual_date_range(query, [], DB_RANGE) is None


def test_exact_streamlit_followup_path_inherits_dates_and_propagates_authenticated_user(monkeypatch):
    """Exercise the app-shaped message history through the authenticated entry point.

    Earlier tests called the fresh-query helper with a constructed history. This
    reproduces dashboard/app.py's result envelope and follows process_query_for_user
    through the actual backend dispatch boundary.
    """
    user_id = "verified-factory-user"
    prior_error = {
        "error": True,
        "function_name": "compare_machine_analytics",
        "arguments": {"machine_ids": MACHINES, "start_date": "2025-05-20", "end_date": "2025-05-30"},
    }
    chat_history = [
        {"role": "user", "content": "Compare production across HMC-2, VC-38, and VTL-4 from 20-05-2025 to 30-05-2025."},
        {"role": "assistant", "content": "Partial comparison", "result": result_context_for_response(prior_error)},
    ]
    selection = _ranking_selection(DB_RANGE["min_date"], DB_RANGE["max_date"])
    monkeypatch.setattr(assistant, "_early_authorization_check", lambda query, uid: None)
    monkeypatch.setattr(assistant, "_current_state_selection", lambda query: None)
    monkeypatch.setattr(assistant, "_specialized_tool_selection", lambda query: selection)
    monkeypatch.setattr(assistant, "get_db_date_range", lambda: dict(DB_RANGE))
    monkeypatch.setattr(assistant, "_application_reference_date", lambda: DB_RANGE["reference_date"])
    monkeypatch.setattr(assistant, "_resolve_machine_params", lambda fn, args, q, user_id=None: (dict(args), None))
    monkeypatch.setattr(assistant, "_validate_machine_existence", lambda fn, args: None)
    monkeypatch.setattr(assistant, "_validate_machine_authorization", lambda fn, args, uid: None)
    monkeypatch.setattr(assistant, "_apply_ranking_authorization_scope", lambda fn, args, uid: dict(args))

    dispatched = {}

    def fake_execute_tool(function_name, arguments, user_id=None):
        dispatched.update(function_name=function_name, arguments=dict(arguments), user_id=user_id)
        return {"status": "error", "state": "UNAVAILABLE", "message": "test dispatch stop"}

    monkeypatch.setattr(assistant, "execute_tool", fake_execute_tool)
    response = assistant.process_query_for_user(
        "Which of these three machines has produced the most parts?",
        user_id=user_id,
        chat_history=chat_history,
    )

    assert response["error"] is True
    assert dispatched["function_name"] == "rank_machines_by_metric"
    assert dispatched["user_id"] == user_id
    assert dispatched["arguments"]["machine_ids"] == MACHINES
    assert dispatched["arguments"]["start_date"] == "2025-05-20"
    assert dispatched["arguments"]["end_date"] == "2025-05-30"


def test_failed_comparison_keeps_only_resolved_scope_for_a_relevant_followup():
    # dashboard/app.py previously replaced every error response's result with
    # None, even when the backend failure followed a fully resolved request.
    failed_comparison = {
        "error": True,
        "function_name": "compare_machine_analytics",
        "arguments": {"machine_ids": MACHINES, "start_date": "2025-05-20", "end_date": "2025-05-30"},
        "reply": "Historical comparison could not be completed.",
        "raw_data": {"internal": "details must not enter chat context"},
    }
    result = result_context_for_response(failed_comparison)
    history = [{"role": "assistant", "content": failed_comparison["reply"], "result": result}]

    assert assistant._contextual_date_range(
        "Which of these three machines has produced the most parts?", history, DB_RANGE
    ) == {"start_date": "2025-05-20", "end_date": "2025-05-30"}
    assert result == {"function_name": "compare_machine_analytics", "arguments": failed_comparison["arguments"]}
