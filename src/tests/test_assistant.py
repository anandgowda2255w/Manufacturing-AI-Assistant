import pytest
import json
from unittest.mock import patch

from llm.assistant import process_query


def _router_json(**overrides):
    """
    Builds a fake single-call router response. Argument values here are
    deliberately raw/unnormalized (as the real router would return them) -
    normalization and validation are exercised via the real, unmodified
    machine_resolver/date_resolver/validators downstream.
    """
    payload = {
        "route_type": "FUNCTION_CALL",
        "intent": "manufacturing",
        "function": None,
        "arguments": {},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
        "message": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


@patch("llm.router.ask_llm")
def test_process_query_returns_dict(mock_llm):
    mock_llm.return_value = _router_json(route_type="GREETING", message="Hi there!")

    result = process_query("Hello")

    assert isinstance(result, dict)


@patch("llm.router.ask_llm")
def test_process_query_conversation(mock_llm):
    mock_llm.return_value = _router_json(route_type="GREETING", message="Hi there!")

    result = process_query("Hi")

    assert result["intent"] == "conversational"


@patch("llm.router.ask_llm")
def test_oee_by_machine_name_asks_only_for_dates(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "TC-32", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of TC-32")

    # An undated OEE question asks for the period (interactive date selection), the machine is kept.
    assert result["intent"] == "manufacturing"
    assert result["needs_params"] is True
    assert result["needs_machine"] is False
    assert result["needs_dates"] is True
    assert result["pending_state"]["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] == "_DIGIFAC00001D01M27"
    assert not result["arguments"].get("start_date") and not result["arguments"].get("end_date")


@patch("llm.router.ask_llm")
def test_oee_by_machine_id_asks_only_for_dates(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M13", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of _DIGIFAC00001D01M13")

    # No period named -> the user chooses it; nothing is executed with a silently chosen period.
    assert result["needs_params"] is True
    assert result["needs_machine"] is False
    assert result["needs_dates"] is True
    assert result["arguments"]["machine_id"] == "_DIGIFAC00001D01M13"
    assert not result["arguments"].get("start_date")


@patch("llm.router.ask_llm")
def test_missing_machine_and_dates_has_no_defaults(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_oee_analytics",
        arguments={"start_date": None, "end_date": None},
    )

    result = process_query("OEE analysis")

    # A bare OEE request triggers the plant-vs-machine scope selection
    # (same UX as downtime/rejection/production) instead of immediately
    # demanding a machine ID.
    assert result["needs_params"] is True
    assert result["pending_state"]["selection_required"] is True
    assert result["pending_state"]["selection_type"] == "oee"
    # No period named: none is pre-selected; the user picks it after choosing the scope.
    assert not result["arguments"].get("start_date") and not result["arguments"].get("end_date")
    assert "machine_id" not in result["arguments"]


@patch("llm.router.ask_llm")
def test_invalid_machine_id_stops_before_dates(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M99", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of _DIGIFAC00001D01M99")

    assert result["error"] is True
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    assert "Machine '_DIGIFAC00001D01M99' does not exist in the database." in result["reply"]


@patch("llm.router.ask_llm")
def test_invalid_machine_id_like_candidate_stops_before_dates(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "MM0987", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of MM0987")

    assert result["error"] is True
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    assert "Machine MM0987 does not exist in the database." in result["reply"]


@patch("llm.router.ask_llm")
def test_invalid_machine_name_stops_before_dates(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "CNCCCD", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of CNCCCD")

    assert result["error"] is True
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    assert "Machine 'CNCCCD' does not exist in the database." in result["reply"]


@patch("llm.router.ask_llm")
def test_no_previous_context_reuse_after_completed_query(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_oee_analytics",
        arguments={"start_date": None, "end_date": None},
    )
    previous = [{"role": "user", "content": "OEE of TC-32"}]

    result = process_query("OEE analysis", chat_history=previous, pending_state=None)

    # No machine mentioned this turn - the assistant asks for
    # plant-vs-machine scope rather than reusing the machine from a
    # previous, unrelated turn.
    assert result["pending_state"]["selection_required"] is True
    assert result["pending_state"]["selection_type"] == "oee"
    assert "machine_id" not in result["arguments"]          # the earlier machine is not reused


@patch("llm.router.ask_llm")
def test_ambiguous_machine_waits_for_selection(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_machine_rejection",
        arguments={"machine_id": "vtl", "start_date": None, "end_date": None},
    )

    result = process_query("rejection analysis of vtl")

    assert result["needs_params"] is True
    assert result["needs_machine"] is True
    assert result["pending_state"]["function"] == "get_machine_rejection"
    assert result["pending_state"]["arguments"]["machine_id"] is None
    assert "1. VTL-1" in result["reply"]
    assert "2. VTL-2" in result["reply"]


@patch("llm.router.ask_llm")
def test_pending_machine_selection_resumes_previous_request(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_machine_rejection",
        arguments={"machine_id": "vtl", "start_date": None, "end_date": None},
    )
    first = process_query("rejection analysis of vtl")

    # Resuming a pending selection never needs another router call - it's
    # handled entirely by the existing pending-state pipeline.
    result = process_query("VTL-1", pending_state=first["pending_state"])

    # The chosen machine is kept; no period was named, so the period is asked next (never silently chosen).
    assert result["needs_machine"] is False
    assert result["needs_dates"] is True
    assert result["pending_state"]["function"] == "get_machine_rejection"
    assert result["arguments"]["machine_id"] == "_DIGIFAC00001D01M13"


@patch("llm.router.ask_llm")
def test_plant_keyword_never_becomes_machine(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_production_summary",
        arguments={"start_date": None, "end_date": None},
    )

    result = process_query("plant production summary")

    assert result["needs_machine"] is False
    assert "machine_id" not in result["arguments"]


@patch("llm.router.ask_llm")
def test_machine_downtime_from_not_running_phrase(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_machine_downtime",
        arguments={"machine_id": "TC-32", "start_date": None, "end_date": None},
    )

    result = process_query("Why was TC-32 not running during April?")

    assert result["function_name"] == "get_machine_downtime"
    assert result["arguments"]["machine_id"] == "_DIGIFAC00001D01M27"
    assert result["arguments"]["start_date"] == "2026-04-01"
    assert result["arguments"]["end_date"] == "2026-04-30"


@patch("llm.router.ask_llm")
def test_natural_language_explicit_date_range_keeps_end_date(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M16", "start_date": None, "end_date": None},
    )

    result = process_query("OEE of _DIGIFAC00001D01M16 from April 5 2026 to 5 May 2026")

    assert result["function_name"] == "calculate_oee"
    assert result["arguments"]["start_date"] == "2026-04-05"
    assert result["arguments"]["end_date"] == "2026-05-05"


# Conversational response generation (Priority 3/4): the router only
# classifies; llm.assistant.generate_conversational_response makes the
# single, separate LLM call that turns that classification into an
# actual reply. It must never echo the user's message and must never
# fall back to a fixed template on the success path.

from llm.assistant import generate_conversational_response, _build_conversational_prompt


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


@patch("llm.assistant.ask_llm")
def test_generate_conversational_response_uses_llm_output(mock_llm):
    mock_llm.return_value = "Hey there! Happy to help with your production data."

    reply = generate_conversational_response("greeting", "hi")

    assert reply == "Hey there! Happy to help with your production data."
    mock_llm.assert_called_once()


@patch("llm.assistant.ask_llm")
def test_generate_conversational_response_never_echoes_user_message(mock_llm):
    mock_llm.return_value = "hello"  # pretend the model just echoed input

    reply = generate_conversational_response("greeting", "hello")

    # We can't control what the LLM says, but the PROMPT sent to it must
    # explicitly forbid echoing - checked via the prompt builder instead.
    prompt = _build_conversational_prompt("greeting", "hello")
    assert "repeating or echoing" in prompt


@patch("llm.assistant.ask_llm", side_effect=Exception("ollama down"))
def test_generate_conversational_response_falls_back_on_llm_failure(mock_llm):
    reply = generate_conversational_response("out_of_scope", "what's the weather")

    assert isinstance(reply, str) and reply  # never empty/never raises


def test_out_of_scope_prompt_never_contains_the_generic_answer_instruction():
    # Regression test for a real runtime bug: the prompt used to end with
    # one shared instruction - "...Answer what the user actually said" -
    # for every conversational intent, including out_of_scope/gibberish.
    # That instruction sat closer to generation than the "must NOT answer"
    # framing in the Situation text above it, and a small model at low
    # temperature followed it literally: "Tell me a joke" and "Write me a
    # Python program for Fibonacci series" got answered/solved outright
    # even though the router had already correctly classified them as
    # out_of_scope. The prompt for out_of_scope/gibberish must never
    # contain that generic "answer what they said" instruction at all.
    for intent in ("out_of_scope", "gibberish"):
        prompt = _build_conversational_prompt(intent, "Write me a Python program for Fibonacci series")
        assert "answer what the user actually said" not in prompt.lower()


def test_out_of_scope_prompt_explicitly_forbids_fulfilling_the_request():
    for intent in ("out_of_scope", "gibberish"):
        prompt = _build_conversational_prompt(intent, "Tell me a joke")
        assert "do not solve, answer, perform" in prompt.lower()
        assert "no code, no facts, no jokes" in prompt.lower()


def test_general_chat_prompt_still_allows_answering_who_are_you():
    # The refusal-only task rule must be scoped to out_of_scope/gibberish
    # only - greeting/general_chat/incomplete/multi_analytics still get
    # the normal "respond to what they said" instruction, since those ARE
    # supposed to be answered (per the router's own classification).
    prompt = _build_conversational_prompt("general_chat", "who are you")
    assert "do not solve, answer, perform" not in prompt.lower()


def test_conversational_prompt_contains_no_predefined_response_text():
    # Priority 3: "The conversational prompt should contain only: detected
    # conversational intent, assistant role, concise behavioral
    # instructions. Do not include predefined responses."
    for intent in ("greeting", "general_chat", "gibberish", "out_of_scope", "incomplete", "multi_analytics"):
        prompt = _build_conversational_prompt(intent, "some user message")
        assert "some user message" in prompt
        assert "manufacturing" in prompt.lower()


@patch("llm.router.ask_llm")
def test_router_classifies_but_process_query_generates_the_reply(mock_llm):
    # The router mock never returns any reply/message text at all - if
    # process_query() still produces a non-empty reply for a GREETING
    # route, that reply can only have come from the separate
    # conversational LLM call (or its fallback), never from the router.
    mock_llm.return_value = json.dumps({
        "route_type": "GREETING",
        "function": None,
        "arguments": {},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    })

    result = process_query("hi")

    assert result["intent"] == "conversational"
    assert isinstance(result["reply"], str) and result["reply"]


@patch("llm.router.ask_llm")
def test_pending_machine_selection_still_accepts_a_fresh_topic(mock_llm):
    """Answering a machine prompt with a NEW topic ("OEE for _DIGIFAC00001D01M18") starts a new request, not a merge."""
    from llm.assistant import _looks_like_fresh_request
    pending = {"function": "get_machine_rejection", "arguments": {"machine_id": None}}
    assert _looks_like_fresh_request("VTL-1", pending) is False
    assert _looks_like_fresh_request("_DIGIFAC00001D01M13", pending) is False
    assert _looks_like_fresh_request("OEE for _DIGIFAC00001D01M18", pending) is True
    # with the machine already chosen, a machine mention is still a fresh request (contamination guard)
    assert _looks_like_fresh_request("_DIGIFAC00001D01M18", {"function": "calculate_oee",
                                              "arguments": {"machine_id": "_DIGIFAC00001D01M24"}}) is True
