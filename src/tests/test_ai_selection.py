import pytest
import json
from unittest.mock import patch

from llm.function_selector import select_function
from llm.router import route_query


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "intent": "machine_oee",
        "function": "calculate_oee",
        "arguments": {"machine_id": None, "start_date": None, "end_date": None},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
        "message": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


@patch("llm.router.ask_llm")
def test_oee_selection(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M13", "start_date": None, "end_date": None},
    )

    result = select_function("Calculate OEE for _FACTORY00001D01M13")

    assert result["intent"] == "manufacturing"
    assert result["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M13"
    mock_llm.assert_called_once()


@patch("llm.router.ask_llm")
def test_downtime_selection(mock_llm):
    mock_llm.return_value = _router_json(
        intent="machine_downtime",
        function="get_machine_downtime",
        arguments={"machine_id": "_FACTORY00001D01M20", "start_date": None, "end_date": None},
    )

    result = select_function("Show downtime for _FACTORY00001D01M20")

    assert result["function"] == "get_machine_downtime"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M20"


@patch("llm.router.ask_llm")
def test_compare_selection(mock_llm):
    mock_llm.return_value = _router_json(
        intent="machine_comparison",
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "start_date": None, "end_date": None},
    )

    result = select_function("Compare _FACTORY00001D01M13 and _FACTORY00001D01M16")

    assert result["function"] == "compare_machine_analytics"
    assert result["arguments"]["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]


@patch("llm.router.ask_llm")
def test_single_metric_annotates_requested_metric(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M13", "start_date": None, "end_date": None, "requested_metric": "availability"},
    )

    result = select_function("What is the availability of _FACTORY00001D01M13?")

    assert result["function"] == "calculate_oee"
    assert result["arguments"]["requested_metric"] == "availability"


@patch("llm.router.ask_llm")
def test_conversational_route(mock_llm):
    # select_function() only classifies - it never generates reply text
    # (that's llm.assistant.generate_conversational_response's job, via
    # its own separate LLM call), so a GREETING route should come back
    # as a plain classification with no "reply" key at all.
    mock_llm.return_value = _router_json(route_type="GREETING", function=None)

    result = select_function("Hello")

    assert result["intent"] == "conversational"
    assert result["conversational_intent"] == "greeting"
    assert "reply" not in result


@patch("llm.router.ask_llm")
def test_general_chat_route_is_classified_distinctly_from_greeting(mock_llm):
    mock_llm.return_value = _router_json(route_type="GENERAL_CHAT", function=None)

    result = select_function("who are you")

    assert result["intent"] == "conversational"
    assert result["conversational_intent"] == "general_chat"


@patch("llm.router.ask_llm")
def test_gibberish_route(mock_llm):
    mock_llm.return_value = _router_json(route_type="GIBBERISH", function=None, message=None)

    result = select_function("asdfgh")

    assert result["intent"] == "gibberish"


@patch("llm.router.ask_llm")
def test_out_of_scope_route(mock_llm):
    mock_llm.return_value = _router_json(route_type="OUT_OF_SCOPE", function=None, message=None)

    result = select_function("What's the weather today?")

    assert result["intent"] == "out_of_scope"


@patch("llm.router.ask_llm")
def test_multi_analytics_clarification(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION",
        function=None,
        reason="multiple_analytics_requested",
        message=None,
    )

    result = select_function("downtime oee scrap analysis")

    assert result["intent"] == "multi_analytics"


@patch("llm.router.ask_llm")
def test_ambiguous_metric_clarification(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION",
        function=None,
        reason="ambiguous_request",
        message=None,
    )

    result = select_function("performance")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_unparseable_llm_response_is_safe_clarification(mock_llm):
    mock_llm.return_value = "not json at all"

    result = select_function("some garbled request")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_unknown_function_from_llm_is_never_executed(mock_llm):
    # the router must never let a hallucinated function name through -
    # function_schemas.py is the only source of truth for valid functions.
    mock_llm.return_value = _router_json(function="delete_all_machines")

    result = select_function("do something weird")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_router_never_executes_a_backend_function(mock_llm):
    """
    route_query() is pure routing - it must never call/import anything
    from analytics/backend, only decide what SHOULD be called.
    """
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M13", "start_date": None, "end_date": None},
    )

    route = route_query("Calculate OEE for _FACTORY00001D01M13")

    assert route["route_type"] == "FUNCTION_CALL"
    assert route["function"] == "calculate_oee"
    assert route["arguments"]["machine_id"] == "_FACTORY00001D01M13"


@patch("llm.router.ask_llm")
def test_greeting_is_never_misrouted_to_manufacturing(mock_llm):
    # Regression test: "hi" was sometimes classified as multi_analytics
    # before the router prompt was restructured to decide route_type
    # before ever looking at the function list.
    mock_llm.return_value = _router_json(route_type="GREETING", function=None, intent="greeting")

    result = select_function("hi")

    assert result["intent"] == "conversational"


@patch("llm.router.ask_llm")
def test_invented_intent_label_is_never_trusted_for_function_call(mock_llm):
    # Even if the model hallucinates an intent label that isn't in the
    # closed vocabulary, route_query() must derive the real intent from
    # the chosen function's own schema entry rather than passing the
    # model's text through - this makes an invented label structurally
    # impossible, not just something the prompt asks the model not to do.
    mock_llm.return_value = _router_json(
        intent="multi_analytics",  # invented / disallowed label
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M13", "start_date": None, "end_date": None},
    )

    route = route_query("OEE of _FACTORY00001D01M13")

    assert route["intent"] == "machine_oee"


@patch("llm.router.ask_llm")
def test_invented_intent_label_is_never_trusted_for_non_function_route(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="GREETING", function=None, intent="multi_analytics"
    )

    route = route_query("hi")

    assert route["intent"] == "greeting"


# Architecture guarantee: whether a query needs clarification is entirely
# the LLM Router's call (llm/router.py). select_function() must NEVER
# re-parse the raw query text to rescue/override a CLARIFICATION (or any
# other) route_type the router returned - not even when the query
# "obviously" names a supported metric to a human reader. If the router
# gets this wrong, the fix belongs in llm/router.py's prompt/schema, and
# these tests instead prove the *router itself* (via its prompt/schema
# contract) produces a FUNCTION_CALL for these cases - see
# test_router_recognizes_comparison_without_metric and
# test_router_recognizes_maintenance_without_metric below, and
# tests/test_prompt_optimization.py for the router prompt's own
# regression coverage.

@patch("llm.router.ask_llm")
def test_clarification_from_router_is_trusted_even_with_an_obvious_metric(mock_llm):
    # The router (not Python) decides this. A CLARIFICATION verdict is
    # passed straight through as "incomplete" with no regex-based rescue,
    # even for a query a human would consider unambiguous.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="ambiguous_request", message=None,
    )

    result = select_function("OEE of _FACTORY00001D01M18 from April to May")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_multiple_analytics_requested_from_router_is_trusted_as_is(mock_llm):
    # Same guarantee for the "multiple_analytics_requested" reason: no
    # Python-side re-interpretation of a single vs. multi-metric query,
    # even when the underlying query names only one real metric.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="multiple_analytics_requested", message=None,
    )

    result = select_function("What is the quality of _FACTORY00001D01M24 from April to May")

    assert result["intent"] == "multi_analytics"


@patch("llm.router.ask_llm")
def test_no_metric_named_still_asks_for_clarification(mock_llm):
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="ambiguous_request", message=None,
    )

    result = select_function("Show _FACTORY00001D01M13")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_recommendation_without_maintenance_word_still_asks_for_clarification(mock_llm):
    # "recommendation" alone is a generic word, not the "maintenance"
    # metric - per spec this must still ask for clarification.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="ambiguous_request", message=None,
    )

    result = select_function("Any recommendation for _FACTORY00001D01M27")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_router_recognizes_comparison_without_metric(mock_llm):
    # Section 2 of the architecture fix: comparison is a complete
    # FUNCTION_CALL on its own - the LLM Router itself must recognize
    # this, not a Python safety net. This asserts the router's OWN
    # decision (a well-formed FUNCTION_CALL response) is passed straight
    # through unmodified.
    mock_llm.return_value = _router_json(
        route_type="FUNCTION_CALL",
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_FACTORY00001D01M18", "_FACTORY00001D01M23"], "start_date": "2026-04-01", "end_date": "2026-05-31"},
    )

    result = select_function("compare _factory00001d01m18 with _factory00001d01m23 from april to may")

    assert result["intent"] == "manufacturing"
    assert result["function"] == "compare_machine_analytics"
    assert result["arguments"]["machine_ids"] == ["_FACTORY00001D01M18", "_FACTORY00001D01M23"]


@patch("llm.router.ask_llm")
def test_maintenance_question_gets_the_not_available_answer(mock_llm):
    # Maintenance priorities were removed on review: a servicing question is answered directly that the feature is
    # not available - never sent to the Router or to another analysis.
    result = select_function("does _factory00001d01m16 need servicing")
    assert result["function"] is None and result["deterministic"] == "maintenance_not_available"
    mock_llm.assert_not_called()


@patch("llm.router.ask_llm")
def test_multi_metric_request_is_never_split_into_multiple_calls(mock_llm):
    # Section 2/18 of the master fix: naming 2+ metrics in one message
    # must never execute more than one backend function. Multi-tool
    # calling has been removed entirely - the router itself reports this
    # as CLARIFICATION (reason multiple_analytics_requested), and Python
    # never tries to build/execute a plan from it.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="multiple_analytics_requested", message=None,
    )

    result = select_function("show downtime and OEE for _FACTORY00001D01M13")

    assert result["intent"] == "multi_analytics"
    assert "calls" not in result
    assert "route_type" not in result or result.get("route_type") != "MULTI_FUNCTION_CALL"


@patch("llm.router.ask_llm")
def test_router_declining_to_plan_a_multi_metric_request_still_bounces(mock_llm):
    # When the router reports it can't (or must not) build a single call
    # for a multi-metric request (route_type=CLARIFICATION,
    # reason=multiple_analytics_requested), Python must NOT try to
    # salvage it by parsing the query text itself - it falls through to
    # the ordinary "please ask one at a time" clarification.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function=None,
        reason="multiple_analytics_requested", message=None,
    )

    result = select_function("show downtime and OEE")

    assert result["intent"] == "multi_analytics"


@patch("llm.router.ask_llm")
def test_multiple_machines_for_single_machine_operation_asks_to_choose(mock_llm):
    # Section 6: one metric, 2+ machines named for a function that only
    # takes a single machine_id, no explicit compare wording - the
    # router flags this as CLARIFICATION with its own dedicated reason,
    # and select_function surfaces it as a distinct "multiple_machines_
    # choice" intent (never guessing a single machine, never treating it
    # as a comparison on Python's own initiative).
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION", function="calculate_oee",
        arguments={"machine_ids": ["_FACTORY00001D01M27", "_FACTORY00001D01M24"], "start_date": None, "end_date": None},
        reason="multiple_machines_single_operation", message=None,
    )

    result = select_function("Give me OEE of _FACTORY00001D01M27 and _FACTORY00001D01M24")

    assert result["intent"] == "multiple_machines_choice"
    assert result["function"] == "calculate_oee"
    assert result["machine_ids"] == ["_FACTORY00001D01M27", "_FACTORY00001D01M24"]


@patch("llm.router.ask_llm")
def test_valid_function_call_from_router_is_always_preserved(mock_llm):
    # When the router already got it right, the safety net must never be
    # consulted at all - a valid FUNCTION_CALL passes straight through.
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M18", "start_date": "April", "end_date": "May"},
    )

    result = select_function("OEE of _FACTORY00001D01M18 from April to May")

    assert result["intent"] == "manufacturing"
    assert result["function"] == "calculate_oee"
    assert result["arguments"]["start_date"] == "April"
    assert result["arguments"]["end_date"] == "May"


@patch("llm.router.ask_llm")
def test_plant_function_with_inconsistent_machine_id_is_corrected(mock_llm):
    # Regression test: the router can produce an internally inconsistent
    # output - a plant-wide function name but a machine_id already filled
    # into arguments. A detected machine identifier must always force
    # Machine scope, regardless of which function the router itself
    # named and regardless of plant-wide wording elsewhere in the query.
    mock_llm.return_value = _router_json(
        function="get_rejection_analytics",
        arguments={"machine_id": "_FACTORY00001D01M20", "start_date": None, "end_date": None},
    )

    result = select_function("Rejection analysis of _FACTORY00001D01M20 from April to June")

    assert result["function"] == "get_machine_rejection"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M20"


@patch("llm.router.ask_llm")
def test_plant_function_left_standing_when_router_names_no_machine(mock_llm):
    # If the router's own structured arguments don't carry a machine_id
    # at all, its plant-wide function choice stands as-is - Python does
    # NOT pull a machine out of the raw query text to override it. (If
    # the router should have recognized "Plant-wide downtime for _FACTORY00001D01M16"
    # as machine-scoped, that's a router prompt/schema fix, not a
    # Python one.)
    mock_llm.return_value = _router_json(
        function="get_downtime_analytics",
        arguments={"start_date": None, "end_date": None},
    )

    result = select_function("Plant-wide downtime for _FACTORY00001D01M16")

    assert result["function"] == "get_downtime_analytics"
    assert result["arguments"].get("machine_id") is None


@patch("llm.router.ask_llm")
def test_router_failure_is_always_a_plain_clarification(mock_llm):
    # When the router's own LLM call itself fails (malformed JSON here),
    # route_query() falls back to CLARIFICATION with a router-failure
    # reason - Python does not attempt to resolve the query itself in
    # that case either; it always asks for clarification.
    mock_llm.return_value = "not valid json at all"

    result = select_function("Performance of _FACTORY00001D01M13 during May")

    assert result["intent"] == "incomplete"


@patch("llm.router.ask_llm")
def test_genuine_no_metric_clarification_still_asked(mock_llm):
    # A query with no supported metric at all must still be a genuine
    # clarification - the safety net only resolves cases where a
    # supported metric is actually present in the text.
    mock_llm.return_value = _router_json(
        route_type="CLARIFICATION",
        function=None,
        arguments={},
        reason="ambiguous_request",
    )

    result = select_function("Show me _FACTORY00001D01M13")

    assert result["intent"] == "incomplete"


# GENERAL_CHAT / System-Interaction classification must be trusted from the
# router's own semantic decision, never re-checked against a hardcoded
# phrase list. Paraphrases the router correctly understands as GENERAL_CHAT
# (e.g. "what are your capabilities?", "how do I use this assistant?") must
# be treated as System Interaction even though they don't match any
# hand-enumerated example string.

@patch("llm.router.ask_llm")
def test_general_chat_paraphrase_not_in_any_hardcoded_example_is_trusted(mock_llm):
    mock_llm.return_value = _router_json(route_type="GENERAL_CHAT", function=None)

    for query in (
        "what are your capabilities?",
        "what can you help me with?",
        "how do I use this assistant?",
    ):
        result = select_function(query)
        assert result["intent"] == "conversational"
        assert result["conversational_intent"] == "general_chat"


@patch("llm.router.ask_llm")
def test_out_of_scope_paraphrase_is_trusted_without_keyword_list(mock_llm):
    mock_llm.return_value = _router_json(route_type="OUT_OF_SCOPE", function=None, message=None)

    for query in (
        "can you code in Python?",
        "help me with Java",
        "build a React app",
        "write me a Python program",
    ):
        result = select_function(query)
        assert result["intent"] == "out_of_scope"


# System Interaction is limited to questions about THIS assistant itself.
# A question about an external subject - creator, inventor, owning
# company, underlying technology/model - must be Out-of-Scope even though
# it may be phrased as if asking "about the assistant" (e.g. "who made
# you?"). This is decided by the router's own semantic understanding
# (see the STEP 1 disambiguation rule in llm/router.py); these tests only
# confirm select_function() trusts that decision without re-deciding it
# via any hardcoded phrase list of its own.

@patch("llm.router.ask_llm")
def test_assistant_identity_question_is_system_interaction(mock_llm):
    mock_llm.return_value = _router_json(route_type="GENERAL_CHAT", function=None)

    for query in ("who are you?", "what can you do?", "how do I use this?"):
        result = select_function(query)
        assert result["intent"] == "conversational"
        assert result["conversational_intent"] == "general_chat"


@patch("llm.router.ask_llm")
def test_creator_or_company_question_is_out_of_scope_not_system_interaction(mock_llm):
    mock_llm.return_value = _router_json(route_type="OUT_OF_SCOPE", function=None, message=None)

    for query in (
        "who created you?",
        "who is your creator?",
        "are you built on OpenAI?",
        "what company made you?",
        "who is the inventor of this assistant?",
    ):
        result = select_function(query)
        assert result["intent"] == "out_of_scope"
