import json
from unittest.mock import patch

from llm.assistant import process_query
from llm.ambiguity import process_query as ambiguity_process_query


def _router_json(**overrides):
    payload = {
        "route_type": "OUT_OF_SCOPE",
        "function": None,
        "arguments": {},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


@patch("llm.assistant.get_db_date_range", side_effect=AssertionError("manufacturing setup ran before classification"))
@patch("llm.assistant.select_function", side_effect=AssertionError("manufacturing selector ran for out-of-scope query"))
@patch("llm.router.ask_llm")
def test_out_of_scope_terminates_before_database_or_pending_pipeline(mock_llm, mock_selector, mock_db_range):
    mock_llm.return_value = _router_json(route_type="OUT_OF_SCOPE")
    pending_state = {
        "function": "calculate_oee",
        "arguments": {"machine_id": None, "start_date": None, "end_date": None},
    }

    result = process_query("Why server was down", pending_state=pending_state)

    assert result["intent"] == "out_of_scope"
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    mock_selector.assert_not_called()
    mock_db_range.assert_not_called()


@patch("llm.assistant.get_db_date_range", side_effect=AssertionError("manufacturing setup ran before classification"))
@patch("llm.assistant.select_function", side_effect=AssertionError("manufacturing selector ran for system interaction query"))
@patch("llm.router.ask_llm")
def test_system_interaction_terminates_before_database_or_pending_pipeline(mock_llm, mock_selector, mock_db_range):
    mock_llm.return_value = _router_json(route_type="GENERAL_CHAT")

    result = process_query(
        "What can you do?",
        pending_state={
            "function": "get_machine_downtime",
            "arguments": {"machine_id": None, "start_date": None, "end_date": None},
        },
    )

    assert result["intent"] == "conversational"
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    mock_selector.assert_not_called()
    mock_db_range.assert_not_called()


@patch("llm.assistant.get_db_date_range", side_effect=AssertionError("wrapper manufacturing setup ran before classification"))
@patch("llm.assistant.select_function", side_effect=AssertionError("wrapper let stale selector enter manufacturing pipeline"))
@patch("llm.router.ask_llm")
def test_ambiguity_wrapper_releases_stale_selector_to_classifier(mock_llm, mock_selector, mock_db_range):
    mock_llm.return_value = _router_json(route_type="OUT_OF_SCOPE")
    pending_state = {
        "selection_required": True,
        "selection_type": "downtime",
        "function": None,
        "arguments": {},
    }

    result = ambiguity_process_query("Why server was down", pending_state=pending_state)

    assert result["intent"] == "out_of_scope"
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    mock_selector.assert_not_called()
    mock_db_range.assert_not_called()


@patch("llm.assistant.get_db_date_range", side_effect=AssertionError("coding request entered manufacturing setup"))
@patch("llm.assistant.select_function", side_effect=AssertionError("coding request entered manufacturing selector"))
@patch("llm.router.ask_llm")
def test_coding_request_terminates_at_out_of_scope_classification(mock_llm, mock_selector, mock_db_range):
    mock_llm.return_value = _router_json(query_class="OUT_OF_SCOPE")

    result = process_query("Write me a Python program")

    assert result["intent"] == "out_of_scope"
    assert result["needs_params"] is False
    assert result["pending_state"] is None
    mock_selector.assert_not_called()
    mock_db_range.assert_not_called()
