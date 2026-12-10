"""
Regression tests for:

  - CONTEXTUAL-SUBSET ranking (section 8 of the fix request): "Among
    them, which machine has the highest downtime?" after a two-machine
    comparison must rank ONLY those two machines, not the whole plant -
    while an unreferenced ranking question ("Which machine has the
    highest downtime?") must stay plant-wide, exactly as before.

  - Arbitrary rank positions (section 7): "second highest", "third
    lowest", and multiple positions in one query ("highest and lowest").

  - Ranking + authorization (section 10): a ranking question must never
    surface a machine, value, or "winner" the current user is not
    authorized for.

These are split into two layers, matching the existing test-suite style:
llm/function_selector.select_function() is tested directly (router LLM
mocked, standing in for what the LLM Router itself is contractually
responsible for producing - see llm/router.py's CONTEXT RULE) for
routing/argument-shaping, and analytics.analytics_engine.
rank_machines_by_metric() is tested directly for the backend
computation itself.
"""

import json
import uuid
from unittest.mock import patch

import pytest

from analytics.analytics_engine import get_db_date_range, rank_machines_by_metric
from tests.support.test_identities import make_user, grant_user_machine
from llm.function_selector import select_function
from llm.assistant import process_query_for_user, execute_and_respond_for_user


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


DB_RANGE = get_db_date_range()


def _admin():
    """The backend fails closed without a user (U-12): use an admin assigned every synthetic machine."""
    from tests.support.test_identities import TEST_MACHINE_CATALOG
    return make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]


def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": "compare_machine_analytics",
        "arguments": {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "start_date": None, "end_date": None},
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
    user = make_user("operator", (f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")))
    return user["user_id"]


@pytest.fixture
def partially_authorized_user():
    """Authorized for _FACTORY00001D01M13 and _FACTORY00001D01M16 only."""
    user = make_user("operator", ("_FACTORY00001D01M13", "_FACTORY00001D01M16"))
    return user["user_id"]


# A. CONTEXTUAL-SUBSET ranking vs PLANT-WIDE ranking (section 8, section 28
#    end-to-end sequence steps 1-4)

@patch("llm.router.ask_llm")
def test_ranking_without_contextual_reference_stays_plant_wide(mock_llm):
    """'Which machine has the highest downtime?' right after a comparison
    is a brand-new, independent question - plant-wide. The router's own
    structured output reflects that directly (this is the router's job,
    per its CONTEXT RULE - not something Python re-derives)."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )

    result = select_function(
        "Which machine has the highest downtime?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M13 with _FACTORY00001D01M16"},
            {"role": "assistant", "content": "_FACTORY00001D01M13 vs _FACTORY00001D01M16..."},
        ],
    )

    assert result["function"] == "rank_machines_by_metric"
    assert "machine_ids" not in result["arguments"]
    assert "machine1" not in result["arguments"]
    assert "machine2" not in result["arguments"]


@patch("llm.router.ask_llm")
def test_among_them_scopes_ranking_to_previous_two_machines(mock_llm):
    """'Among them, which machine has the highest downtime?' must rank
    ONLY the two machines from the immediately preceding comparison. The
    router's own structured output resolves "them" via its CONTEXT RULE
    and returns machine_ids directly - Python preserves that exactly."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={
            "metric": "downtime", "order": "desc", "limit": None,
            "start_date": None, "end_date": None,
            "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"],
        },
    )

    result = select_function(
        "Among them, which machine has the highest downtime?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M13 with _FACTORY00001D01M16"},
            {"role": "assistant", "content": "_FACTORY00001D01M13 vs _FACTORY00001D01M16..."},
        ],
    )

    assert result["function"] == "rank_machines_by_metric"
    assert sorted(result["arguments"].get("machine_ids") or []) == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]


@patch("llm.router.ask_llm")
def test_which_one_of_them_also_scopes_to_previous_machines(mock_llm):
    """A different phrasing of the same contextual class ('which of
    them') resolves the same way when the router's own structured output
    says so - proving Python preserves it regardless of phrasing, not
    that Python is the one recognizing the phrasing."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={
            "metric": "production", "order": "asc", "limit": None,
            "start_date": None, "end_date": None,
            "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"],
        },
    )

    result = select_function(
        "Which of them has the lowest production?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M13 with _FACTORY00001D01M16"},
            {"role": "assistant", "content": "_FACTORY00001D01M13 vs _FACTORY00001D01M16..."},
        ],
    )

    assert result["function"] == "rank_machines_by_metric"
    assert sorted(result["arguments"].get("machine_ids") or []) == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]
    assert result["arguments"]["order"] == "asc"


@patch("llm.router.ask_llm")
def test_contextual_reference_with_no_prior_multi_machine_set_stays_plant_wide(mock_llm):
    """No previous multi-machine turn to resolve 'them' to - must not
    invent a subset (ambiguity rule); falls back to plant-wide rather
    than guessing."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )

    result = select_function(
        "Among them, which machine has the highest downtime?",
        chat_history=[
            {"role": "user", "content": "What is the OEE of _FACTORY00001D01M21?"},
            {"role": "assistant", "content": "_FACTORY00001D01M21's OEE is..."},
        ],
    )

    assert result["function"] == "rank_machines_by_metric"
    assert "machine_ids" not in result["arguments"]


@patch("llm.router.ask_llm")
def test_explicit_new_machine_after_comparison_is_not_merged(mock_llm):
    """Section 6: an explicit new machine always replaces, never merges
    with, previous entity scope."""
    mock_llm.return_value = _router_json(
        function="get_machine_production_summary",
        arguments={"machine_id": "_FACTORY00001D01M21", "start_date": None, "end_date": None},
    )

    result = select_function(
        "What is the OEE of _FACTORY00001D01M21?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M13 and _FACTORY00001D01M16."},
            {"role": "assistant", "content": "_FACTORY00001D01M13 vs _FACTORY00001D01M16..."},
        ],
    )

    assert result["function"] == "get_machine_production_summary"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M21"


# B. Arbitrary rank positions (section 7)

@patch("llm.router.ask_llm")
def test_second_highest_is_parsed_as_a_rank_request(mock_llm):
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "production", "order": "desc", "limit": None, "start_date": None, "end_date": None,
                    "rank_requests": [{"order": "desc", "position": 2}]},
    )
    result = select_function("Which machine produced the second highest number of units?")
    assert result["function"] == "rank_machines_by_metric"
    assert result["arguments"]["rank_requests"] == [{"order": "desc", "position": 2}]


@patch("llm.router.ask_llm")
def test_highest_and_lowest_requests_both_positions(mock_llm):
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "oee", "order": "desc", "limit": None, "start_date": None, "end_date": None,
                    "rank_requests": [{"order": "desc", "position": 1}, {"order": "asc", "position": 1}]},
    )
    result = select_function("Which machine has the highest and lowest OEE?")
    assert result["function"] == "rank_machines_by_metric"
    assert result["arguments"]["rank_requests"] == [
        {"order": "desc", "position": 1},
        {"order": "asc", "position": 1},
    ]


@patch("llm.router.ask_llm")
def test_second_highest_and_third_lowest_combined(mock_llm):
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "production", "order": "desc", "limit": None, "start_date": None, "end_date": None,
                    "rank_requests": [{"order": "desc", "position": 2}, {"order": "asc", "position": 3}]},
    )
    result = select_function("Which machine produced the second highest and third lowest number of units?")
    assert result["function"] == "rank_machines_by_metric"
    assert result["arguments"]["rank_requests"] == [
        {"order": "desc", "position": 2},
        {"order": "asc", "position": 3},
    ]


@patch("llm.router.ask_llm")
def test_plain_highest_does_not_produce_rank_requests(mock_llm):
    """The ordinary single-winner case must keep using the pre-existing
    order/limit representation - rank_requests is additive, not a
    replacement for the common case."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )
    result = select_function("Which machine has the highest downtime?")
    assert "rank_requests" not in result["arguments"]


def test_backend_rank_requests_are_computed_deterministically():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="production", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
        rank_requests=[{"order": "desc", "position": 2}, {"order": "asc", "position": 3}],
    )
    assert result["status"] == "success"
    entries = result["data"]["rank_requests"]
    assert len(entries) == 2

    ranking = result["data"]["ranking"]
    desc_sorted = sorted(ranking, key=lambda r: r["value"], reverse=True)
    asc_sorted = sorted(ranking, key=lambda r: r["value"])

    assert entries[0]["machine_id"] == desc_sorted[1]["machine_id"]
    assert entries[0]["position"] == 2
    assert entries[1]["machine_id"] == asc_sorted[2]["machine_id"]
    assert entries[1]["position"] == 3


def test_backend_rank_request_position_beyond_available_machines_errors_gracefully():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="production", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
        rank_requests=[{"order": "desc", "position": 999}],
    )
    assert result["status"] == "success"
    assert "error" in result["data"]["rank_requests"][0]


# C. Contextual-subset ranking at the backend level, and machine_ids=[]
#    (authorized-for-nothing) must return no data, never everything.

def test_backend_machine_ids_restricts_candidate_pool():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="downtime", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
        machine_ids=["_FACTORY00001D01M13", "_FACTORY00001D01M16"],
    )
    assert result["status"] == "success"
    ids_in_result = {row["machine_id"] for row in result["data"]["ranking"]}
    assert ids_in_result <= {"_FACTORY00001D01M13", "_FACTORY00001D01M16"}
    assert result["data"]["scope"] == "subset"


def test_backend_empty_machine_ids_means_no_data_not_everything():
    """An empty (but explicitly provided) machine_ids list must never be
    silently treated as 'no filter' - that would leak every machine to a
    user authorized for none of them."""
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="downtime", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
        machine_ids=[],
    )
    assert result["status"] == "error"


def test_backend_none_machine_ids_means_plant_wide():
    result = rank_machines_by_metric(user_id=_admin(), 
        metric="downtime", order="desc",
        start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
        machine_ids=None,
    )
    assert result["status"] == "success"
    assert result["data"]["scope"] == "plant"


# D. Ranking + authorization, end-to-end (section 10)

@patch("llm.router.ask_llm")
def test_ranking_never_leaks_unauthorized_machines_end_to_end(mock_llm, partially_authorized_user):
    """A user authorized for only _FACTORY00001D01M13/_FACTORY00001D01M16 must never see any other
    machine as the ranking winner, even though the plant has 10."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )
    result = process_query_for_user(
        "Which machine has the highest downtime for the complete dataset?", user_id=partially_authorized_user,
    )
    assert result.get("function_name") == "rank_machines_by_metric"
    raw = result.get("raw_data") or {}
    ranking = (raw.get("data") or {}).get("ranking") or []
    assert ranking, "expected a ranking result restricted to authorized machines"
    for row in ranking:
        assert row["machine_id"] in ("_FACTORY00001D01M13", "_FACTORY00001D01M16")


def test_ranking_with_zero_authorized_machines_returns_no_data_not_error_crash():
    user = make_user("operator")
    result = execute_and_respond_for_user(
        "rank_machines_by_metric",
        {"metric": "downtime", "order": "desc",
         "start_date": DB_RANGE["min_date"], "end_date": DB_RANGE["max_date"]},
        user_id=user["user_id"],
    )
    assert result.get("error") is True


@patch("llm.router.ask_llm")
def test_user_with_explicit_assignments_for_every_machine_gets_full_scoped_ranking(mock_llm, fully_authorized_user):
    """An explicit full assignment set covers the synthetic catalogue; role alone grants nothing."""
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )
    result = process_query_for_user(
        "Which machine has the highest downtime for the complete dataset?", user_id=fully_authorized_user,
    )
    raw = result.get("raw_data") or {}
    ranking = (raw.get("data") or {}).get("ranking") or []
    assert len(ranking) >= 8  # every authorized machine with data, not just one/two


# E. Full end-to-end sequence from section 28 of the fix request

@patch("llm.router.ask_llm")
def test_section_28_end_to_end_sequence(mock_llm, fully_authorized_user):
    # 1. Compare _FACTORY00001D01M13 with _FACTORY00001D01M16 from April to May.
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "start_date": "2026-04-01", "end_date": "2026-05-31"},
    )
    first = process_query_for_user("Compare _FACTORY00001D01M13 with _FACTORY00001D01M16 from April to May.", user_id=fully_authorized_user)
    history = [
        {"role": "user", "content": "Compare _FACTORY00001D01M13 with _FACTORY00001D01M16 from April to May."},
        {"role": "assistant", "content": first.get("reply", "")},
    ]

    # 2. Which machine has the highest downtime? -> plant-wide. The
    # router's own structured output must reflect this directly (its
    # CONTEXT RULE decides this is NOT a contextual "them" reference).
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )
    second = process_query_for_user(
        "Which machine has the highest downtime for the complete dataset?", user_id=fully_authorized_user, chat_history=history,
    )
    assert second.get("function_name") == "rank_machines_by_metric"
    # plant-wide: authorization scoping still injects machine_ids (the
    # user's full authorized set), but it must NOT be narrowed down to
    # just the previous comparison's _FACTORY00001D01M13/_FACTORY00001D01M16.
    second_scope = sorted((second.get("arguments") or {}).get("machine_ids") or [])
    assert second_scope != ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]
    assert len(second_scope) >= 8

    # 3/4. Compare again, then "Among them, which machine has the highest
    # downtime?" -> _FACTORY00001D01M13/_FACTORY00001D01M16 only. The router's own structured output
    # resolves "them" directly via its CONTEXT RULE.
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "start_date": "2026-04-01", "end_date": "2026-05-31"},
    )
    third = process_query_for_user("Compare _FACTORY00001D01M13 with _FACTORY00001D01M16 from April to May.", user_id=fully_authorized_user)
    history = [
        {"role": "user", "content": "Compare _FACTORY00001D01M13 with _FACTORY00001D01M16 from April to May."},
        {"role": "assistant", "content": third.get("reply", ""), "result": third},     # as the app keeps it
    ]
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={
            "metric": "downtime", "order": "desc", "limit": None,
            "start_date": None, "end_date": None,
            "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"],
        },
    )
    fourth = process_query_for_user(
        "Among them, which machine has the highest downtime?",
        user_id=fully_authorized_user, chat_history=history,
    )
    assert fourth.get("function_name") == "rank_machines_by_metric"
    assert sorted((fourth.get("arguments") or {}).get("machine_ids") or []) == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]
    # "among them" also keeps the comparison's period (a ranking no longer defaults to the whole history)
    assert ((fourth.get("arguments") or {}).get("start_date"), (fourth.get("arguments") or {}).get("end_date")) == (
        (third.get("arguments") or {}).get("start_date"), (third.get("arguments") or {}).get("end_date"))
