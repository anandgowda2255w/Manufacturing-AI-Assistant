"""No machine and no plant words -> ask machine-wise or plant-wide; follow-ups to a plant answer keep its scope."""
import json
from unittest.mock import patch

from llm import assistant
from llm.assistant import process_query


def _route(**overrides):
    payload = {"route_type": "FUNCTION_CALL", "intent": "manufacturing", "function": None, "arguments": {},
               "missing_parameters": [], "confidence": 0.9, "reason": None, "message": None}
    payload.update(overrides)
    return json.dumps(payload)


_PLANT_HISTORY = [
    {"role": "user", "content": "What is the plant OEE last month"},
    {"role": "assistant", "content": "Plant-wide OEE was 41.01%.",
     "result": {"function_name": "get_oee_analytics",
                "arguments": {"start_date": "2026-05-01", "end_date": "2026-05-31"},
                "raw_data": {"status": "success", "data": {"scope": "plant", "oee": 41.01}}}},
]


def _executed(monkeypatch):
    calls = []
    monkeypatch.setattr(assistant, "_execute_and_respond",
                        lambda fn, args, *a, **k: calls.append((fn, dict(args))) or {"reply": "ran", "function_name": fn})
    return calls


@patch("llm.router.ask_llm")
def test_router_incomplete_metric_without_scope_shows_scope_buttons(mock_llm):
    mock_llm.return_value = _route(route_type="CLARIFICATION", reason="ambiguous_request")
    result = process_query("rejection last week")
    assert result["pending_state"]["selection_required"] is True
    assert result["pending_state"]["selection_type"] == "rejection"


@patch("llm.router.ask_llm")
def test_router_incomplete_with_plant_words_runs_plant_function(mock_llm, monkeypatch):
    calls = _executed(monkeypatch)
    mock_llm.return_value = _route(route_type="CLARIFICATION", reason="ambiguous_request")
    process_query("plant oee for May 2026")
    assert [fn for fn, _ in calls] == ["get_oee_analytics"]


def test_plant_production_alias_also_asks_scope():
    # (the full production path first requires an authenticated user; the scope rule itself is checked here)
    args = {"start_date": "2026-05-01", "end_date": "2026-05-31"}
    assert assistant._requires_scope_selection("get_plant_production_summary", "production for May 2026", args)
    assert not assistant._requires_scope_selection("get_plant_production_summary", "plant production for May 2026", args)
    assert assistant._scope_selection_response("get_plant_production_summary", args)["pending_state"][
        "selection_type"] == "production"


@patch("llm.router.ask_llm")
def test_followup_to_plant_answer_keeps_plant_scope(mock_llm, monkeypatch):
    calls = _executed(monkeypatch)
    mock_llm.return_value = _route(function="get_downtime_analytics",
                                   arguments={"start_date": None, "end_date": None})
    result = process_query("and the downtime for the same period", chat_history=_PLANT_HISTORY)
    assert not (result.get("pending_state") or {}).get("selection_required")
    assert [fn for fn, _ in calls] == ["get_downtime_analytics"]


@patch("llm.router.ask_llm")
def test_new_metric_question_after_plant_answer_asks_scope_again(mock_llm, monkeypatch):
    calls = _executed(monkeypatch)
    mock_llm.return_value = _route(function="get_oee_analytics", arguments={"start_date": None, "end_date": None})
    result = process_query("what is the oee for May 2026", chat_history=_PLANT_HISTORY)
    assert result["pending_state"]["selection_required"] is True
    assert calls == []


@patch("llm.router.ask_llm")
def test_signed_in_user_is_still_asked_for_scope(mock_llm):
    # A real user's authorized machines are filled in as machine_ids before the scope check; they are not machines
    # the user named, so the scope question must still be asked (observed: plant answer without asking).
    from llm.assistant import process_query_for_user
    from tests.support.test_identities import make_user
    user = make_user("operator", ("_FACTORY00001D01M13", "_FACTORY00001D01M16"))
    mock_llm.return_value = _route(function="get_oee_analytics", arguments={"start_date": None, "end_date": None})
    result = process_query_for_user("What is the OEE for May 2026", user_id=user["user_id"])
    assert result["pending_state"]["selection_required"] is True
    assert not result["pending_state"]["arguments"].get("machine_ids")


def test_followup_detection_needs_a_previous_plant_answer():
    machine_history = [_PLANT_HISTORY[0], dict(_PLANT_HISTORY[1], result={
        "function_name": "calculate_oee", "arguments": {"machine_id": "_FACTORY00001D01M13"}})]
    assert assistant._plant_scope_from_context({}, "what about the downtime", _PLANT_HISTORY)
    assert not assistant._plant_scope_from_context({}, "what about the downtime", machine_history)
    assert not assistant._plant_scope_from_context({}, "what about the downtime", [])
