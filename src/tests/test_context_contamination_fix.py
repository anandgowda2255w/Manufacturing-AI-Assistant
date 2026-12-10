"""
Regression tests for the reported routing-contamination bug:

    User: Compare two machines            -> compare_machine_analytics,
                                              machine_ids=["_FACTORY00001D01M18", "_FACTORY00001D01M24"]
    User: Which machine has highest downtime?

The second query is a brand-new, independent ranking question and must
NOT inherit machine_ids from the first.

ARCHITECTURE NOTE: whether/how to reuse a machine from conversation
History is decided entirely by the LLM Router itself (see
llm/router.py's CONTEXT RULE) - it is part of the router's structured
FUNCTION_CALL output, not something Python infers by comparing the
router's output against the raw query text. These tests therefore mock
the router returning its own CORRECT, self-consistent structured
decision for each scenario, and verify that:
  (a) select_function() passes a self-consistent router decision
      through unchanged, and
  (b) Python never INJECTS a machine value pulled from history into a
      structured request that didn't itself carry one - the one
      "parameter safety" guarantee that remains in
      llm/function_selector.py, and it does no raw-text comparison to
      provide it: it simply never adds anything the router didn't
      already return.
"""

import json
from unittest.mock import patch

from llm.function_selector import select_function


def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": "compare_machine_analytics",
        "arguments": {"machine_ids": ["_FACTORY00001D01M18", "_FACTORY00001D01M24"], "start_date": None, "end_date": None},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


# Scenario 6 (per architecture review): a previous turn compared _FACTORY00001D01M18 and
# _FACTORY00001D01M24. The CURRENT query is a ranking question, and the router's own
# structured output correctly reflects that (rank_machines_by_metric, no
# machine_ids) - Python must pass this straight through, not convert it
# back to a comparison using the prior turn's machines.

@patch("llm.router.ask_llm")
def test_ranking_query_with_correct_router_output_after_comparison_context(mock_llm):
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )

    result = select_function(
        "Which machine has highest downtime",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M18 and _FACTORY00001D01M24"},
            {"role": "assistant", "content": "_FACTORY00001D01M18 vs _FACTORY00001D01M24 comparison..."},
        ],
    )

    assert result["function"] == "rank_machines_by_metric"
    assert result["arguments"]["metric"] == "downtime"
    assert "machine_ids" not in result["arguments"] or not result["arguments"]["machine_ids"]


# Contextual comparison: "which one" explicitly refers back to the prior
# comparison. The router's own structured output already carries
# machine_ids=["_FACTORY00001D01M18","_FACTORY00001D01M24"] for this turn - Python preserves it exactly
# (this is the router's contextual decision to make, not Python's).

@patch("llm.router.ask_llm")
def test_contextual_followup_router_output_is_preserved(mock_llm):
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_FACTORY00001D01M18", "_FACTORY00001D01M24"], "start_date": None, "end_date": None},
    )

    result = select_function(
        "Which one has higher downtime?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M18 and _FACTORY00001D01M24"},
            {"role": "assistant", "content": "_FACTORY00001D01M18 vs _FACTORY00001D01M24 comparison..."},
        ],
    )

    assert result["function"] == "compare_machine_analytics"
    assert result["arguments"]["machine_ids"] == ["_FACTORY00001D01M18", "_FACTORY00001D01M24"]


# New machine query: the router's own structured output correctly names
# the machine the CURRENT query is actually about (_FACTORY00001D01M21), even though the
# prior turn discussed different machines - Python preserves it exactly,
# without comparing it against (or "correcting" it from) the raw text.

@patch("llm.router.ask_llm")
def test_new_machine_query_with_correct_router_output_is_preserved(mock_llm):
    mock_llm.return_value = _router_json(
        function="get_machine_downtime",
        arguments={"machine_id": "_FACTORY00001D01M21", "start_date": None, "end_date": None},
    )

    result = select_function(
        "Show _FACTORY00001D01M21 downtime",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M18 and _FACTORY00001D01M24"},
            {"role": "assistant", "content": "_FACTORY00001D01M18 vs _FACTORY00001D01M24 comparison..."},
        ],
    )

    assert result["function"] == "get_machine_downtime"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M21"


# Anaphoric follow-up ("its"): the router's own structured output resolves
# it to the previously-discussed machine - again, the router's own
# contextual decision, preserved as-is by Python.

@patch("llm.router.ask_llm")
def test_anaphoric_its_router_output_is_preserved(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_FACTORY00001D01M18", "start_date": None, "end_date": None},
    )

    result = select_function(
        "What is its OEE?",
        chat_history=[
            {"role": "user", "content": "Which machine has highest downtime?"},
            {"role": "assistant", "content": "_FACTORY00001D01M18 (VTL-3) has the highest downtime."},
        ],
    )

    assert result["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] == "_FACTORY00001D01M18"


# Parameter-safety guarantee (kept, per architecture review): if the
# router's OWN structured output for the CURRENT turn is plant-wide (no
# machine_id at all), Python must never inject a machine value pulled
# from conversation History into it. This is the one contamination
# safeguard that remains - and it works by never adding anything, not by
# comparing the router's output against the raw query text.

@patch("llm.router.ask_llm")
def test_plant_wide_router_output_never_gets_a_history_machine_injected(mock_llm):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": None, "start_date": None, "end_date": None},
    )

    result = select_function(
        "What is the OEE?",
        chat_history=[
            {"role": "user", "content": "Compare _FACTORY00001D01M18 and _FACTORY00001D01M24"},
            {"role": "assistant", "content": "_FACTORY00001D01M18 vs _FACTORY00001D01M24 comparison..."},
        ],
    )

    assert result["function"] == "calculate_oee"
    assert result["arguments"]["machine_id"] is None
