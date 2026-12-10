import pytest

from llm.tool_executor import execute_tool
from backend.function_registry import FUNCTION_REGISTRY


def test_invalid_tool():

    result = execute_tool(
        "dummy_function",
        {}
    )

    assert isinstance(result, dict)
    assert result["status"] == "error"


def test_calculate_oee_missing_params():

    result = execute_tool(
        "calculate_oee",
        {}
    )

    assert isinstance(result, dict)
    assert result["status"] == "error"


def test_compare_missing_arguments():

    result = execute_tool(
        "compare_machine_analytics",
        {}
    )

    assert result["status"] == "error"


def test_production_ranking_receives_authenticated_user_id(monkeypatch):
    captured = {}

    def rank(**kwargs):
        captured.update(kwargs)
        return {"status": "success", "data": {"ranking": []}}

    monkeypatch.setitem(FUNCTION_REGISTRY, "rank_machines_by_metric", rank)
    result = execute_tool("rank_machines_by_metric", {"metric": "production"}, user_id="factory-user-17")

    assert result["status"] == "success"
    assert captured["user_id"] == "factory-user-17"
