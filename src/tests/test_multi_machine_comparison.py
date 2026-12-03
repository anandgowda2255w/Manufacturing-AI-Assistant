import pytest
"""
Regression tests for the reported multi-machine comparison bug (master
prompt section 3/4):

    "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18" used to extract only machine1=_DIGIFAC00001D01M13,
    machine2=_DIGIFAC00001D01M16 and silently drop _DIGIFAC00001D01M18, because
    compare_machine_analytics only ever accepted a fixed two-machine
    (machine1, machine2) signature.

Covers:
  - analytics_engine.compare_machine_analytics itself now taking a
    dynamic machine_ids list (2, 3, 5, or every machine plant-wide).
  - llm/function_selector.py's routing layer: which machines are being
    compared is decided entirely by the LLM Router itself (see
    llm/router.py's own multi-machine comparison examples, e.g.
    "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18" -> machine_ids:["_DIGIFAC00001D01M13","_DIGIFAC00001D01M16","_DIGIFAC00001D01M18"]).
    Python only normalizes the shape of whatever machine_ids list the
    router already returned (legacy-key cleanup, ID casing) - it never
    re-extracts machine mentions from the raw query text to second-guess
    or "complete" an under-extracted router result. These tests
    therefore mock the router returning the full, correct list (what
    the router's own prompt/schema contract commits it to producing)
    and verify Python preserves it exactly.
"""

import json
from unittest.mock import patch

from analytics.analytics_engine import get_db_date_range, compare_machine_analytics
from backend.function_registry import FUNCTION_REGISTRY
from llm.function_schemas import FUNCTION_SCHEMAS
from llm.assistant import REQUIRED_PARAMS
from llm.function_selector import select_function


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


DB_RANGE = get_db_date_range()


def _admin():
    """The backend fails closed without a user (U-12): use an admin assigned every synthetic machine."""
    from tests.support.test_identities import TEST_MACHINE_CATALOG, make_user
    return make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]


# Backend function: analytics_engine.compare_machine_analytics

def test_compare_schema_no_longer_has_machine1_machine2():
    schema = next(s for s in FUNCTION_SCHEMAS if s["name"] == "compare_machine_analytics")
    assert "machine1" not in schema["parameters"]["properties"]
    assert "machine2" not in schema["parameters"]["properties"]
    assert "machine_ids" in schema["parameters"]["properties"]
    # machine_ids is optional - omitting it entirely means "compare all
    # machines" (plant-wide), never a required two-slot pair.
    assert schema["parameters"]["required"] == ["start_date", "end_date"]


def test_required_params_derived_for_compare():
    assert REQUIRED_PARAMS["compare_machine_analytics"] == ["start_date", "end_date"]


def test_compare_two_machines_backend():
    result = compare_machine_analytics(user_id=_admin(), 
        machine_ids=["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"],
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    assert {row["machine_id"] for row in result["data"]} == {"_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"}


def test_compare_three_machines_backend_does_not_drop_third():
    result = compare_machine_analytics(user_id=_admin(), 
        machine_ids=["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"],
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    assert {row["machine_id"] for row in result["data"]} == {"_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"}


def test_compare_five_machines_backend():
    ids = ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18", "_DIGIFAC00001D01M20", "_DIGIFAC00001D01M21"]
    result = compare_machine_analytics(user_id=_admin(), 
        machine_ids=ids, start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    assert {row["machine_id"] for row in result["data"]} == set(ids)


def test_compare_all_machines_backend_resolves_full_set_dynamically():
    # machine_ids=None means plant-wide - the backend resolves the
    # actual machine set itself, nothing is hardcoded/enumerated by the
    # caller and no fixed count (e.g. "10") is assumed anywhere here.
    from analytics.analytics_engine import get_all_machines
    all_ids = {m["machine_id"] for m in get_all_machines()}

    result = compare_machine_analytics(user_id=_admin(), 
        machine_ids=None, start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    assert {row["machine_id"] for row in result["data"]} == all_ids


def test_compare_requires_dates():
    result = compare_machine_analytics(user_id=_admin(), machine_ids=["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"])
    assert result["status"] == "error"


def test_compare_single_machine_is_an_error():
    result = compare_machine_analytics(user_id=_admin(), 
        machine_ids=["_DIGIFAC00001D01M13"], start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "error"


def test_compare_registered_and_callable_via_registry():
    fn = FUNCTION_REGISTRY["compare_machine_analytics"]
    result = fn(user_id=_admin(), machine_ids=["_DIGIFAC00001D01M20", "_DIGIFAC00001D01M21", "_DIGIFAC00001D01M23"],
                start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    assert result["status"] == "success"
    assert len(result["data"]) == 3


# Routing layer: llm/function_selector.py's select_function(), with the
# router's own LLM call mocked (same approach as
# tests/test_context_contamination_fix.py) so these hold regardless of
# what the small local routing model actually returns.

def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": "compare_machine_analytics",
        "arguments": {"machine_ids": None, "start_date": None, "end_date": None},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


@patch("llm.router.ask_llm")
def test_two_machine_comparison_routes_correctly(mock_llm):
    mock_llm.return_value = _router_json(arguments={"machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"], "start_date": None, "end_date": None})
    result = select_function("Compare _DIGIFAC00001D01M13 and _DIGIFAC00001D01M16")
    assert result["function"] == "compare_machine_analytics"
    assert result["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"]


@patch("llm.router.ask_llm")
def test_three_machine_comparison_never_drops_the_third_machine(mock_llm):
    # The router's own structured output must name all three machines
    # (this is what its prompt/schema commits it to) - Python preserves
    # the full list exactly, dropping none of it.
    mock_llm.return_value = _router_json(arguments={"machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"], "start_date": None, "end_date": None})

    result = select_function("Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18")

    assert result["function"] == "compare_machine_analytics"
    assert result["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"]


@patch("llm.router.ask_llm")
def test_five_machine_comparison_keeps_every_machine(mock_llm):
    mock_llm.return_value = _router_json(
        arguments={"machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18", "_DIGIFAC00001D01M20", "_DIGIFAC00001D01M21"], "start_date": None, "end_date": None}
    )

    result = select_function("Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16, _DIGIFAC00001D01M18, _DIGIFAC00001D01M20 and _DIGIFAC00001D01M21")

    assert result["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18", "_DIGIFAC00001D01M20", "_DIGIFAC00001D01M21"]


@patch("llm.router.ask_llm")
def test_compare_all_machines_resolves_to_plant_wide_scope(mock_llm):
    mock_llm.return_value = _router_json()

    result = select_function("Compare all machines")

    assert result["function"] == "compare_machine_analytics"
    # None = plant-wide; the backend resolves the actual machine set -
    # the router/selector layer never enumerates _DIGIFAC00001D01M13.._DIGIFAC00001D01M41 itself.
    assert result["arguments"]["machine_ids"] is None


@patch("llm.router.ask_llm")
def test_compare_every_machine_natural_variant(mock_llm):
    mock_llm.return_value = _router_json()
    result = select_function("Compare every machine")
    assert result["arguments"]["machine_ids"] is None


@patch("llm.router.ask_llm")
def test_compare_all_available_machines_natural_variant(mock_llm):
    mock_llm.return_value = _router_json()
    result = select_function("Compare all available machines")
    assert result["arguments"]["machine_ids"] is None


@patch("llm.router.ask_llm")
def test_contextual_ranking_after_three_machine_comparison(mock_llm):
    # "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18" establishes context; "which one has
    # the highest downtime?" is a contextual ranking question. The
    # router's own structured output resolves this via its CONTEXT RULE
    # and returns machine_ids=["_DIGIFAC00001D01M13","_DIGIFAC00001D01M16","_DIGIFAC00001D01M18"] directly.
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={
            "metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None,
            "machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"],
        },
    )
    history = [{"role": "user", "content": "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18"}]

    result = select_function("Which one has the highest downtime?", chat_history=history)

    assert result["function"] == "rank_machines_by_metric"
    assert result["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18"]


@patch("llm.router.ask_llm")
def test_context_switches_to_new_machine_set(mock_llm):
    # A later "Compare _DIGIFAC00001D01M24, _DIGIFAC00001D01M25 and _DIGIFAC00001D01M27" must replace the earlier
    # _DIGIFAC00001D01M13/_DIGIFAC00001D01M16/_DIGIFAC00001D01M18 context, not merge with it - the router's own
    # structured output reflects the newer set directly.
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={
            "metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None,
            "machine_ids": ["_DIGIFAC00001D01M24", "_DIGIFAC00001D01M25", "_DIGIFAC00001D01M27"],
        },
    )
    history = [
        {"role": "user", "content": "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18"},
        {"role": "assistant", "content": "_DIGIFAC00001D01M13 has the highest downtime among _DIGIFAC00001D01M13, _DIGIFAC00001D01M16, _DIGIFAC00001D01M18."},
        {"role": "user", "content": "Compare _DIGIFAC00001D01M24, _DIGIFAC00001D01M25 and _DIGIFAC00001D01M27"},
    ]

    result = select_function("Which of them has the highest downtime?", chat_history=history)

    assert result["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M24", "_DIGIFAC00001D01M25", "_DIGIFAC00001D01M27"]


@patch("llm.router.ask_llm")
def test_explicit_new_machine_overrides_stale_comparison_context(mock_llm):
    # After comparing _DIGIFAC00001D01M13/_DIGIFAC00001D01M16/_DIGIFAC00001D01M18, "Calculate OEE of _DIGIFAC00001D01M24" must use
    # _DIGIFAC00001D01M24 alone - never merge in the earlier comparison's machines.
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M24", "start_date": None, "end_date": None},
    )
    history = [{"role": "user", "content": "Compare _DIGIFAC00001D01M13, _DIGIFAC00001D01M16 and _DIGIFAC00001D01M18"}]

    result = select_function("Calculate OEE of _DIGIFAC00001D01M24", chat_history=history)

    assert result["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] == "_DIGIFAC00001D01M24"
    assert "machine_ids" not in result["arguments"] or not result["arguments"].get("machine_ids")


# main.py's standalone /compare REST endpoint (separate stateless API
# surface, not the chat pipeline) - live-verified end-to-end (real DB,
# real FastAPI TestClient) after the analytics_engine.compare_machine_analytics
# signature change, since this endpoint calls it directly and was found,
# during this fix, to still be passing (machine1, machine2, start_date,
# end_date) positionally - i.e. genuinely broken by the refactor until
# main.py was updated to call compare_machine_analytics(user_id=_admin(), machine_ids=...).

def test_compare_rest_endpoint_still_works_after_signature_change(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    from tests.support.rest_helpers import make_user, user_headers

    client = TestClient(main.app)
    resp = client.get(
        "/compare",
        params={
            "machine1": "_DIGIFAC00001D01M13", "machine2": "_DIGIFAC00001D01M16",
            "start_date": DB_RANGE["min_date"], "end_date": DB_RANGE["max_date"],
        },
        headers=user_headers(make_user("admin")),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert {row["machine_id"] for row in body["data"]} == {"_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"}

