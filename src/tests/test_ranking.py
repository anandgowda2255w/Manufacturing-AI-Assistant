"""
Tests for the new rank_machines_by_metric backend function and its
integration points (schema, registry, response formatting).

Covers acceptance-criteria Test 4/5/6 from the fix request: ranking,
lowest-metric ranking, and top-N ranking must all be resolved by the
backend (sorting/limiting), never by the response LLM.
"""

from analytics.analytics_engine import get_db_date_range, rank_machines_by_metric
from backend.function_registry import FUNCTION_REGISTRY
from llm.function_schemas import FUNCTION_SCHEMAS
from llm.assistant import _format_ranking_reply, REQUIRED_PARAMS


DB_RANGE = get_db_date_range()


def _admin():
    """The backend fails closed without a user (U-12): use an admin assigned every synthetic machine."""
    from tests.support.test_identities import TEST_MACHINE_CATALOG, make_user
    return make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]


def test_rank_machines_by_metric_is_registered():
    assert "rank_machines_by_metric" in FUNCTION_REGISTRY
    assert FUNCTION_REGISTRY["rank_machines_by_metric"] is rank_machines_by_metric


def test_rank_machines_by_metric_schema_present():
    names = {schema["name"] for schema in FUNCTION_SCHEMAS}
    assert "rank_machines_by_metric" in names
    schema = next(s for s in FUNCTION_SCHEMAS if s["name"] == "rank_machines_by_metric")
    assert schema["parameters"]["required"] == ["metric"]
    # never requires a machine parameter - ranking is always plant-wide
    assert "machine_id" not in schema["parameters"]["properties"]
    assert "machine1" not in schema["parameters"]["properties"]


def test_required_params_derived_for_ranking():
    # metric from the schema; the period since 20 Nov 2026 (an undated ranking asks instead of using all history)
    assert REQUIRED_PARAMS["rank_machines_by_metric"] == ["metric", "start_date", "end_date"]


def test_rank_downtime_desc_backend_computes_winner():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="downtime", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    ranking = result["data"]["ranking"]
    # backend must have actually sorted descending
    values = [row["value"] for row in ranking]
    assert values == sorted(values, reverse=True)
    assert result["data"]["top"] == ranking[0]


def test_rank_oee_asc_returns_lowest_first():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="oee", order="asc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    values = [row["value"] for row in result["data"]["ranking"]]
    assert values == sorted(values)


def test_rank_top_n_limits_results():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="downtime", order="desc", limit=3,
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    assert result["status"] == "success"
    assert len(result["data"]["ranking"]) == 3
    assert result["data"]["requested_limit"] == 3


def test_rank_unsupported_metric_errors():
    result = rank_machines_by_metric(user_id=_admin(), metric="not_a_metric", start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    assert result["status"] == "error"


# Deterministic (no-LLM) response formatting

def test_format_ranking_reply_single_winner_states_answer_directly():
    data = {
        "metric": "downtime",
        "order": "desc",
        "requested_limit": None,
        "ranking": [
            {"machine_id": "_FACTORY00001D01M18", "machine_name": "VTL-3", "value": 6563},
            {"machine_id": "_FACTORY00001D01M24", "machine_name": "TMC-2", "value": 5288},
        ],
    }
    reply = _format_ranking_reply(data)
    assert "_FACTORY00001D01M18" in reply
    assert "VTL-3" in reply
    assert "highest" in reply
    assert "6,563" in reply
    # never introduces unrelated metrics
    assert "availability" not in reply.lower()
    assert "performance" not in reply.lower()


def test_format_ranking_reply_lowest_order_says_lowest():
    data = {
        "metric": "oee",
        "order": "asc",
        "requested_limit": None,
        "ranking": [{"machine_id": "_FACTORY00001D01M16", "machine_name": "VTL-2", "value": 61.2}],
    }
    reply = _format_ranking_reply(data)
    assert "lowest" in reply
    assert "61.20%" in reply


def test_format_ranking_reply_top_n_lists_all_requested():
    data = {
        "metric": "downtime",
        "order": "desc",
        "requested_limit": 3,
        "ranking": [
            {"machine_id": "_FACTORY00001D01M18", "machine_name": "VTL-3", "value": 6563},
            {"machine_id": "_FACTORY00001D01M24", "machine_name": "TMC-2", "value": 5288},
            {"machine_id": "_FACTORY00001D01M13", "machine_name": "VTL-1", "value": 4000},
        ],
    }
    reply = _format_ranking_reply(data)
    assert "1. _FACTORY00001D01M18" in reply
    assert "2. _FACTORY00001D01M24" in reply
    assert "3. _FACTORY00001D01M13" in reply


def test_bare_position_rank_requests_from_the_router_are_positions_in_the_requested_order():
    """Live Groq Router output for 'Which machine has the second-highest production?': rank_requests=[2]."""
    full = rank_machines_by_metric(user_id=_admin(), metric="downtime", order="desc",
                                   start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    result = rank_machines_by_metric(user_id=_admin(), metric="downtime", order="desc", rank_requests=[2],
                                     start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    assert result["status"] == "success"
    entry = result["data"]["rank_requests"][0]
    assert entry["order"] == "desc" and entry["position"] == 2
    assert entry["machine_id"] == full["data"]["ranking"][1]["machine_id"]
