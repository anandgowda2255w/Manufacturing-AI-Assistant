"""
Regression tests for the "no multi-tool calling" architecture (master
fix sections 2, 18, 19, 20).

An earlier version of this codebase let the LLM Router return a
MULTI_FUNCTION_CALL route_type, and llm.assistant would execute every
{function, arguments} call in that plan and combine the results into one
reply. The master fix explicitly forbids this: one user request must
produce either ONE analytical function call, or a conversational
clarification asking the user to narrow their request - never several
backend calls executed at once, no matter how the LLM would have liked
to decompose the request.

These tests prove:
  - route_query()/select_function() never return a MULTI_FUNCTION_CALL
    shape any more - route_type is gone from ROUTE_TYPES entirely, so
    even a (mocked) LLM response claiming it is safely rejected.
  - A message naming 2+ metrics that the router classifies as
    multiple_analytics_requested becomes the multi_analytics intent in
    select_function. (Since 2026-11-16 a plain list of measures for one
    machine or the plant is answered measure by measure before the router
    is asked - see tests/test_multi_measure.py.)
  - A message naming one metric but 2+ machines for a function that only
    accepts a single machine_id (not a comparison) becomes a distinct
    "multiple_machines_choice" clarification (section 6) instead of
    guessing a machine or silently comparing.
  - The full end-to-end pending_state follow-up flow for that
    clarification: "compare" (or "both") switches to
    compare_machine_analytics over the exact machines named; naming one
    machine runs the original single-machine function for it.
"""

import json
import uuid
from unittest.mock import patch

import pytest

from tests.support.test_identities import make_user
from llm.router import route_query, ROUTE_TYPES
from llm.function_selector import select_function
from llm.assistant import process_query_for_user


def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": None,
        "arguments": {},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


def _unique_username(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.fixture
def fully_authorized_user():
    user = make_user("operator", ("_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24", "_DIGIFAC00001D01M27"))
    return user["user_id"]


# A. MULTI_FUNCTION_CALL no longer exists as a route_type at all.

def test_multi_function_call_is_not_a_valid_route_type():
    assert "MULTI_FUNCTION_CALL" not in ROUTE_TYPES


@patch("llm.router.ask_llm")
def test_route_query_rejects_a_multi_function_call_plan_even_if_the_llm_returns_one(mock_llm):
    # Defense in depth: even if a provider hallucinates the old shape,
    # it must never be trusted or executed - fail closed to CLARIFICATION.
    mock_llm.return_value = json.dumps({
        "route_type": "MULTI_FUNCTION_CALL",
        "calls": [
            {"function": "get_machine_downtime", "arguments": {"machine_id": "_DIGIFAC00001D01M13"}},
            {"function": "calculate_oee", "arguments": {"machine_id": "_DIGIFAC00001D01M13"}},
        ],
        "confidence": 0.9,
    })

    route = route_query("irrelevant")

    assert route["route_type"] == "CLARIFICATION"
    assert "calls" not in route


# B. Two metrics in one message -> one clarification, never two calls.

@patch("llm.router.ask_llm")
def test_two_metrics_for_one_machine_is_a_single_clarification(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", reason="multiple_analytics_requested",
    )

    result = select_function("Give me downtime and OEE of _DIGIFAC00001D01M13")

    assert result["intent"] == "multi_analytics"
    assert "calls" not in result


@patch("llm.assistant.ask_llm")
@patch("llm.router.ask_llm")
def test_end_to_end_two_metrics_runs_both_measures(mock_router, mock_response, fully_authorized_user):
    """Changed 2026-11-16 at the user's request: a plain list of measures for one machine ("downtime and OEE of
    _DIGIFAC00001D01M13") is answered measure by measure (llm/multi_measure.py) instead of asking to pick one. The router is never
    asked; each measure runs its own function once the period is known."""
    result = process_query_for_user("Give me downtime and OEE of _DIGIFAC00001D01M13", user_id=fully_authorized_user)
    mock_router.assert_not_called()
    pending = result["pending_state"]
    assert result["needs_dates"] and pending["function"] == "get_machine_downtime"
    assert pending["arguments"]["machine_id"] == "_DIGIFAC00001D01M13"
    assert pending["arguments"]["_also_functions"] == ["calculate_oee"]
    assert result["reply"].startswith("I'll show downtime and OEE together.")


# C. Section 6: one metric, 2+ machines, no explicit compare wording.

@patch("llm.router.ask_llm")
def test_multiple_machines_for_single_machine_function_asks_to_choose(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function="calculate_oee",
        arguments={"machine_ids": ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"], "start_date": None, "end_date": None},
        reason="multiple_machines_single_operation",
    )

    result = select_function("Give me OEE of _DIGIFAC00001D01M27 and _DIGIFAC00001D01M24")

    assert result["intent"] == "multiple_machines_choice"
    assert result["function"] == "calculate_oee"
    assert result["machine_ids"] == ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"]


@patch("llm.assistant.ask_llm")
@patch("llm.router.ask_llm")
def test_end_to_end_one_measure_for_two_machines_is_a_side_by_side_comparison(mock_router, mock_response,
                                                                               fully_authorized_user):
    """Changed 2026-11-16 at the user's request: "OEE of _DIGIFAC00001D01M27 and _DIGIFAC00001D01M24" is answered side by side
    (compare_machine_analytics) - the router is not asked and "one machine at a time?" is not asked; only the
    missing period is."""
    mock_router.return_value = _router_json(route_type="FUNCTION_CALL", function="compare_machine_analytics",
                                            arguments={"machine_ids": ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"]})
    mock_response.return_value = "Comparison summary.\nRecommendation: none needed."
    first = process_query_for_user("Give me OEE of _DIGIFAC00001D01M27 and _DIGIFAC00001D01M24", user_id=fully_authorized_user)
    mock_router.assert_not_called()
    assert first.get("error") is False
    assert first["pending_state"]["function"] == "compare_machine_analytics"
    assert sorted(first["pending_state"]["arguments"]["machine_ids"]) == ["_DIGIFAC00001D01M24", "_DIGIFAC00001D01M27"]

    second = process_query_for_user("for the complete dataset", user_id=fully_authorized_user,
                                    pending_state=first["pending_state"])
    assert second.get("error") is False
    assert second.get("function_name") == "compare_machine_analytics"
    assert sorted(second.get("arguments", {}).get("machine_ids")) == ["_DIGIFAC00001D01M24", "_DIGIFAC00001D01M27"]


@patch("llm.assistant.ask_llm")
@patch("llm.router.ask_llm")
def test_end_to_end_machine_choice_reply_resolves_one_machine(mock_router, mock_response, fully_authorized_user):
    """The "one machine at a time or compare?" question can still be answered by naming one machine."""
    mock_router.return_value = _router_json(route_type="FUNCTION_CALL", function="calculate_oee",
                                            arguments={"machine_id": "_DIGIFAC00001D01M27", "start_date": None, "end_date": None})
    mock_response.return_value = "_DIGIFAC00001D01M27 OEE summary.\nRecommendation: none needed."
    pending = {"multi_machine_choice": True, "function": "calculate_oee", "machine_ids": ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"],
               "arguments": {"start_date": None, "end_date": None}}
    second = process_query_for_user("_DIGIFAC00001D01M27 for the complete dataset", user_id=fully_authorized_user,
                                    pending_state=pending)
    assert second.get("error") is False
    assert second.get("function_name") == "calculate_oee"
    assert second.get("arguments", {}).get("machine_id") == "_DIGIFAC00001D01M27"


@patch("llm.assistant.ask_llm")
@patch("llm.router.ask_llm")
def test_end_to_end_multiple_machines_compare_reply_switches_to_comparison(mock_router, mock_response, fully_authorized_user):
    mock_router.return_value = _router_json(
        route_type="CLARIFICATION", function="calculate_oee",
        arguments={"machine_ids": ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"], "start_date": None, "end_date": None},
        reason="multiple_machines_single_operation",
    )
    mock_response.return_value = "Comparison summary.\nRecommendation: none needed."
    pending = {"multi_machine_choice": True, "function": "calculate_oee", "machine_ids": ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"],
               "arguments": {"start_date": None, "end_date": None}}

    second = process_query_for_user(
        "compare both for the complete dataset", user_id=fully_authorized_user,
        pending_state=pending,
    )

    assert second.get("error") is False
    assert second.get("function_name") == "compare_machine_analytics"
    assert second.get("arguments", {}).get("machine_ids") == ["_DIGIFAC00001D01M27", "_DIGIFAC00001D01M24"]
