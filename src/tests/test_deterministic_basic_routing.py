from unittest.mock import patch

import pytest

from llm.function_selector import select_function


@pytest.mark.parametrize("query", [
    "What is the plant-wide downtime?",
    "Show total plant downtime from 2025-05-20 to 2025-05-27",
    "What is the plantwide downtime from 20-05-2025 to 27-05-2025?",
    "Compare downtime across all machines",
])
def test_clear_plant_downtime_requests_are_deterministic_plant_calls(query):
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]), \
         patch("llm.function_selector.route_query", side_effect=AssertionError("LLM route should be bypassed")):
        selected = select_function(query)

    assert selected["function"] == "get_downtime_analytics"
    assert selected["arguments"].get("machine_id") is None


@pytest.mark.parametrize("query", [
    "What is the total downtime of machine M01?",
    "Show daily downtime for machine M01",
])
def test_named_machine_downtime_requests_stay_machine_scoped(query):
    with patch("llm.function_selector.extract_machine_mentions", return_value=["M01"]), \
         patch("llm.function_selector.route_query", side_effect=AssertionError("LLM route should be bypassed")):
        selected = select_function(query)

    assert selected["function"] == "get_machine_downtime"
    assert selected["arguments"]["machine_id"] == "M01"


def test_explicit_machine_comparison_uses_comparison_function():
    with patch("llm.function_selector.extract_machine_mentions", return_value=["M01", "M02"]), \
         patch("llm.function_selector.route_query", side_effect=AssertionError("LLM route should be bypassed")):
        selected = select_function("Compare downtime of M01 and M02")

    assert selected["function"] == "compare_machine_analytics"
    assert selected["arguments"]["machine_ids"] == ["M01", "M02"]


def test_shiftwise_production_request_is_deterministically_production_screen():
    with patch("llm.function_selector.extract_machine_mentions", return_value=["M01"]), \
         patch("llm.function_selector.route_query", side_effect=AssertionError("LLM route should be bypassed")):
        selected = select_function(
            "Show the production of machine M01 for each shift from 20-05-2025 to 27-05-2025"
        )

    assert selected["function"] == "get_machine_production_summary"
    assert selected["arguments"]["machine_id"] == "M01"
    assert selected["arguments"]["calculation_method"] == "production_screen"


@pytest.mark.parametrize("query", [
    "Show the available production tasks and work centres",
    "Show the latest production tasks",
])
def test_task_queries_use_execution_task_path(query):
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]), \
         patch("llm.function_selector.route_query", side_effect=AssertionError("LLM route should be bypassed")):
        selected = select_function(query)

    assert selected["function"] == "get_production_order_progress"
    assert selected["arguments"]["tasks_only"] is True
    assert selected["arguments"].get("latest", False) == ("latest" in query)


# Screenshot regressions: single-machine OEE, rejection and "each configured shift" wording.

def test_parts_rejected_on_one_machine_is_a_rejection_question_not_production():
    from llm.function_selector import _specialized_tool_selection
    r = _specialized_tool_selection("How many parts were rejected on _DIGIFAC00001D01M13")
    assert r["function"] == "get_machine_rejection" and r["arguments"]["machine_id"] == "_DIGIFAC00001D01M13"


def test_each_configured_shift_uses_the_production_screen_shift_route():
    from llm.function_selector import _specialized_tool_selection
    r = _specialized_tool_selection("How much did _DIGIFAC00001D01M16 produce in each configured shift for complete dataset")
    assert r["function"] == "get_machine_production_summary"
    assert r["arguments"] == {"machine_id": "_DIGIFAC00001D01M16", "calculation_method": "production_screen"}
