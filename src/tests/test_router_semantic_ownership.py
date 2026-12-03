import pytest
import json
from unittest.mock import patch

from llm.function_selector import select_function
from llm.assistant import _resolve_machine_params


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)



def _route(function, arguments):
    return json.dumps({
        "route_type": "FUNCTION_CALL",
        "function": function,
        "arguments": arguments,
        "missing_parameters": [],
        "confidence": 0.95,
        "reason": None,
    })


@patch("llm.router.ask_llm")
def test_missing_machine_is_not_backfilled_from_raw_query(mock_llm):
    mock_llm.return_value = _route(
        "calculate_oee",
        {"machine_id": None, "start_date": "2026-04-01", "end_date": "2026-05-31"},
    )
    result = select_function("What is the OEE of _DIGIFAC00001D01M21?")
    assert result["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] is None


def test_machine_resolver_only_normalizes_router_supplied_values():
    resolved, error = _resolve_machine_params(
        "calculate_oee",
        {"machine_id": "_digifac00001d01m21", "start_date": "2026-04-01", "end_date": "2026-05-31"},
        "completely unrelated text",
    )
    assert error is None
    assert resolved["machine_id"] == "_DIGIFAC00001D01M21"
