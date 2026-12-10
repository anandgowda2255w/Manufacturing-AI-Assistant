"""
Tests for data-driven, LLM-generated recommendations on manufacturing
analytics functions (OEE, availability, performance, quality, production,
downtime, rejection, comparisons, rankings), all produced in the same
single "Response" LLM call that already produces the factual analysis -
never a second inference call, and never a hardcoded per-metric mapping.
"""
from unittest.mock import patch
import re

from llm.assistant import generate_response, _parse_recommendation_reply

# llm/assistant.py and the topic modules split out of it (source checks cover all of them)
SPLIT_ASSISTANT_MODULES = ("llm.assistant", "llm.pipeline_log", "llm.reply_text", "llm.conversation", "llm.prompt_data",
                           "llm.response_prompt", "llm.ranking_reply", "llm.date_params", "llm.response_generation",
                           "llm.request_scope", "llm.standard_responses", "llm.question_choices", "llm.measure_plans")


# _parse_recommendation_reply: numbered-list formatting

def test_strips_leading_numbering_from_recommendation_lines():
    text = "1. Address the high rejection rate on _FACTORY00001D01M20.\n2. Monitor _FACTORY00001D01M16's declining availability."
    recs = _parse_recommendation_reply(text)
    assert recs == [
        "Address the high rejection rate on _FACTORY00001D01M20.",
        "Monitor _FACTORY00001D01M16's declining availability.",
    ]


def test_strips_leading_parenthesized_numbering():
    text = "(1) Reduce downtime on the stamping line."
    assert _parse_recommendation_reply(text) == ["Reduce downtime on the stamping line."]


def test_caps_recommendations_at_two():
    text = "1. First.\n2. Second.\n3. Third."
    assert len(_parse_recommendation_reply(text)) == 2


def test_drops_incomplete_numbered_line():
    text = "1. Complete recommendation here.\n2. Investigate the elevated downtime with"
    assert _parse_recommendation_reply(text) == ["Complete recommendation here."]


# generate_response(): analysis functions surface LLM-generated,
# data-driven recommendations from the single Response call.

@patch("llm.assistant.ask_llm")
def test_analysis_recommendations_come_from_the_llm_reply(mock_ask_llm):
    mock_ask_llm.return_value = (
        "The OEE for VTL-1 was 58%, with availability at 60%.\n\n"
        "Recommendation:\n"
        "1. Investigate the frequent short stops reducing availability on VTL-1."
    )
    raw_data = {"data": [{"machine_id": "_FACTORY00001D01M13", "oee": 58, "availability": 60}]}
    summary, recs = generate_response(
        "calculate_oee", {}, raw_data, user_query="What is the OEE of _FACTORY00001D01M13?"
    )
    assert "58" in summary
    assert recs == ["Investigate the frequent short stops reducing availability on VTL-1."]


@patch("llm.assistant.ask_llm")
def test_analysis_recommendations_change_with_the_data(mock_ask_llm):
    # Different mocked replies for two different (data-driven) situations
    # must produce different recommendation text - never the same fixed
    # string regardless of the underlying data.
    # (replies only restate the data: wording such as "within normal limits" or "higher than typical" is an
    # unsupported benchmark and is rejected - see test_charts_and_grounding.py)
    mock_ask_llm.return_value = (
        "Plant-wide rejection was 2.1%.\n\n"
        "Recommendation:\n"
        "1. Continue current quality control practices, as rejection remains low."
    )
    raw_data = {"data": {"rejection_rate": 2.1}}
    _summary, recs_low = generate_response(
        "get_rejection_analytics", {}, raw_data, user_query="Plant rejection rate"
    )

    mock_ask_llm.return_value = (
        "Plant-wide rejection was 14.7%.\n\n"
        "Recommendation:\n"
        "1. Review the rejection entries behind the 14.7% rate before further output."
    )
    # The second situation must carry its own data: a reply stating 14.7% for data that says 2.1% is an
    # invented figure and is (correctly) replaced by the deterministic answer.
    _summary2, recs_high = generate_response(
        "get_rejection_analytics", {}, {"data": {"rejection_rate": 14.7}}, user_query="Plant rejection rate"
    )

    assert recs_low != recs_high
    assert recs_low == ["Continue current quality control practices, as rejection remains low."]
    assert recs_high == ["Review the rejection entries behind the 14.7% rate before further output."]


@patch("llm.assistant.ask_llm")
def test_no_recommendation_section_yields_empty_recommendations(mock_ask_llm):
    # A reply with no Recommendation section at all (e.g. the model
    # omitted it) must yield an empty list, never an invented one.
    mock_ask_llm.return_value = "The plant-wide OEE was 71% for the selected period."
    raw_data = {"data": {"oee": 71}}
    _summary, recs = generate_response(
        "get_oee_analytics", {}, raw_data, user_query="Plant OEE"
    )
    assert recs == []


# Ranking response: section 18 architecture - ONE Response LLM call
# produces BOTH the natural-language ranking answer and its
# recommendation together (generate_ranking_response), same as every
# other function's generate_response()/generate_multi_response() call.
# The ranking VALUES themselves (data["ranking"]/data["rank_requests"])
# are still 100% deterministic, computed once by rank_machines_by_metric
# before the LLM ever sees them - the LLM only explains those
# already-computed values in natural language; it is never asked to
# (and structurally cannot) recompute, reorder, or invent one.

@patch("llm.assistant.ask_llm")
def test_plant_wide_ranking_gets_a_combined_answer_and_recommendation(mock_ask_llm):
    mock_ask_llm.return_value = (
        "_FACTORY00001D01M23 (NOVA) has the highest downtime at 8,447.\n"
        "Recommendation: Prioritize reviewing downtime drivers for _FACTORY00001D01M23."
    )
    raw_data = {
        "data": {
            "metric": "downtime", "order": "desc", "scope": "plant", "scope_machine_ids": [],
            "ranking": [
                {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
                {"machine_id": "_FACTORY00001D01M18", "machine_name": "VTL", "value": 3120},
            ],
            "top": {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
            "requested_limit": None,
        }
    }
    summary, recs = generate_response(
        "rank_machines_by_metric", {}, raw_data, user_query="Which machine has the highest downtime?"
    )
    # both the answer AND the recommendation came out of the ONE mocked
    # ask_llm call above - not a deterministic-text answer plus a second call.
    assert mock_ask_llm.call_count == 1
    assert "NOVA" in summary      # machine shown by its configured name
    assert recs == ["Prioritize reviewing downtime drivers for _FACTORY00001D01M23."]


@patch("llm.assistant.ask_llm")
def test_ranking_recommendation_prompt_is_grounded_in_the_actual_ranking(mock_ask_llm):
    mock_ask_llm.return_value = "1. Investigate _FACTORY00001D01M23's downtime."
    raw_data = {
        "data": {
            "metric": "downtime", "order": "desc", "scope": "plant", "scope_machine_ids": [],
            "ranking": [{"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447}],
            "top": {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
            "requested_limit": None,
        }
    }
    generate_response(
        "rank_machines_by_metric", {}, raw_data, user_query="Which machine has the highest downtime?"
    )
    prompt_sent = mock_ask_llm.call_args[0][0]
    assert "_FACTORY00001D01M23" in prompt_sent
    assert "8447" in prompt_sent or "8,447" in prompt_sent


@patch("llm.assistant.ask_llm")
def test_contextual_subset_ranking_recommendation_mentions_restricted_scope(mock_ask_llm):
    mock_ask_llm.return_value = "1. _FACTORY00001D01M13 has notably higher downtime than _FACTORY00001D01M16 in this comparison."
    raw_data = {
        "data": {
            "metric": "downtime", "order": "desc", "scope": "subset",
            "scope_machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"],
            "ranking": [
                {"machine_id": "_FACTORY00001D01M13", "machine_name": "VTL", "value": 500},
                {"machine_id": "_FACTORY00001D01M16", "machine_name": "Press", "value": 100},
            ],
            "top": {"machine_id": "_FACTORY00001D01M13", "machine_name": "VTL", "value": 500},
            "requested_limit": None,
        }
    }
    generate_response(
        "rank_machines_by_metric", {}, raw_data,
        user_query="Among them, which machine has the highest downtime?",
    )
    prompt_sent = mock_ask_llm.call_args[0][0]
    assert "_FACTORY00001D01M13, _FACTORY00001D01M16" in prompt_sent or "restricted to" in prompt_sent.lower()


@patch("llm.assistant.ask_llm")
def test_multi_rank_request_recommendation_is_grounded_in_all_positions(mock_ask_llm):
    mock_ask_llm.return_value = "1. Compare _FACTORY00001D01M20 and _FACTORY00001D01M27 for potential root causes."
    raw_data = {
        "data": {
            "metric": "production", "order": "desc", "scope": "plant", "scope_machine_ids": [],
            "ranking": [],
            "rank_requests": [
                {"order": "desc", "position": 2, "machine_id": "_FACTORY00001D01M20", "machine_name": "Press", "value": 900},
                {"order": "asc", "position": 3, "machine_id": "_FACTORY00001D01M27", "machine_name": "VTL", "value": 200},
            ],
            "requested_limit": None,
        }
    }
    generate_response(
        "rank_machines_by_metric", {}, raw_data,
        user_query="Which machine produced the second highest and third lowest number of units?",
    )
    prompt_sent = mock_ask_llm.call_args[0][0]
    assert "_FACTORY00001D01M20" in prompt_sent and "_FACTORY00001D01M27" in prompt_sent


def test_ranking_recommendation_failure_yields_empty_list_not_fabrication():
    with patch("llm.assistant.ask_llm", side_effect=RuntimeError("ollama unavailable")):
        raw_data = {
            "data": {
                "metric": "downtime", "order": "desc", "scope": "plant", "scope_machine_ids": [],
                "ranking": [{"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447}],
                "top": {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
                "requested_limit": None,
            }
        }
        summary, recs = generate_response(
            "rank_machines_by_metric", {}, raw_data, user_query="Which machine has the highest downtime?"
        )
        assert "NOVA" in summary  # deterministic answer still present
        assert recs == []


@patch("llm.assistant.ask_llm")
def test_ranking_answer_is_grounded_in_the_deterministic_facts_via_the_prompt(mock_ask_llm):
    # The model is instructed (via _RANKING_GROUNDING_RULE) to restate the
    # exact backend-computed machine/value, not invent its own - this
    # test proves the GROUNDING mechanism (the correct facts are in the
    # prompt the model sees), which is the same guarantee every other
    # function's Response LLM call already relies on (see
    # _ANALYSIS_FACTUAL_RULE) rather than a code-level rewrite of the
    # model's output.
    mock_ask_llm.return_value = (
        "_FACTORY00001D01M23 (NOVA) has the highest downtime at 8,447.\nRecommendation: Investigate _FACTORY00001D01M23."
    )
    raw_data = {
        "data": {
            "metric": "downtime", "order": "desc", "scope": "plant", "scope_machine_ids": [],
            "ranking": [
                {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
                {"machine_id": "_FACTORY00001D01M18", "machine_name": "VTL", "value": 3120},
            ],
            "top": {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
            "requested_limit": None,
        }
    }
    generate_response(
        "rank_machines_by_metric", {}, raw_data, user_query="Which machine has the highest downtime?"
    )
    prompt_sent = mock_ask_llm.call_args[0][0]
    assert "_FACTORY00001D01M23" in prompt_sent and ("8447" in prompt_sent or "8,447" in prompt_sent)
    assert "never recomputed" in prompt_sent or "never be recomputed" in prompt_sent


def test_ranking_backend_result_is_unaffected_by_generate_ranking_response():
    # generate_response()'s ranking branch must never mutate the
    # deterministic backend result it was handed - the exact same dict
    # object (by value) goes in and comes back out unchanged, proving
    # the LLM call is read-only with respect to the ranking data.
    import copy
    from llm.assistant import generate_ranking_response

    data = {
        "metric": "downtime", "order": "desc", "scope": "plant", "scope_machine_ids": [],
        "ranking": [
            {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
            {"machine_id": "_FACTORY00001D01M18", "machine_name": "VTL", "value": 3120},
        ],
        "top": {"machine_id": "_FACTORY00001D01M23", "machine_name": "NOVA", "value": 8447},
        "requested_limit": None,
    }
    before = copy.deepcopy(data)
    with patch("llm.assistant.ask_llm", return_value="_FACTORY00001D01M23 leads.\nRecommendation: none needed."):
        generate_ranking_response(data, user_query="Which machine has the highest downtime?")
    assert data == before


def test_no_separate_ranking_recommendation_only_call_remains_in_source():
    # Static proof the old two-step (deterministic answer + separate
    # "Ranking Recommendation"-labeled call) architecture is gone, not
    # just that current tests happen to pass - greps the actual source
    # for the removed label/functions.
    import importlib
    import inspect

    # the assistant pipeline and the topic modules split out of it
    source = "\n".join(inspect.getsource(importlib.import_module(name)) for name in SPLIT_ASSISTANT_MODULES)
    assert "Ranking Recommendation" not in source
    assert "_generate_ranking_recommendations" not in source
    assert "_build_ranking_recommendation_prompt" not in source
    # every ask_llm call site left in the module is labeled consistently
    # with the "one combined Response LLM call per function" architecture
    labels = re.findall(r'ask_llm\([^)]*label="([^"]+)"', source)
    assert set(labels) == {"Response", "Response (ranking)", "Response (multi)", "Conversational"}


@patch("llm.assistant.ask_llm")
def test_unauthorized_ranking_facts_never_reach_the_response_llm(mock_ask_llm):
    # End-to-end, real DB, real authorization: a user authorized for
    # _FACTORY00001D01M13 only asks a plant-wide ranking question. The backend result
    # (and therefore the prompt sent to the Response LLM) must contain
    # ONLY _FACTORY00001D01M13 - _FACTORY00001D01M16.._FACTORY00001D01M41 must never appear anywhere the LLM can see,
    # because _apply_ranking_authorization_scope restricts the candidate
    # pool BEFORE the backend even runs, not by filtering the LLM's
    # output afterward.
    import json
    from llm.assistant import process_query_for_user
    from tests.support.test_identities import make_user

    user = make_user("operator", ("_FACTORY00001D01M13",))
    user_id = user["user_id"]

    mock_ask_llm.return_value = json.dumps({
        "route_type": "FUNCTION_CALL", "function": "rank_machines_by_metric",
        "arguments": {"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
        "missing_parameters": [], "confidence": 0.9, "reason": None,
    })
    with patch("llm.router.ask_llm", mock_ask_llm):
        result = process_query_for_user(
            "Which machine has the highest downtime for the complete dataset?", user_id=user_id,
        )

    assert result.get("error") is False
    assert result.get("arguments", {}).get("machine_ids") == ["_FACTORY00001D01M13"]

    # The response LLM receives only facts about the authorized machine.
    response_call = mock_ask_llm.call_args_list[-1]
    prompt_sent = response_call[0][0]
    for other_machine in ("_FACTORY00001D01M16", "_FACTORY00001D01M18", "_FACTORY00001D01M20", "_FACTORY00001D01M21", "_FACTORY00001D01M23", "_FACTORY00001D01M24", "_FACTORY00001D01M25", "_FACTORY00001D01M27", "_FACTORY00001D01M41"):
        assert other_machine not in prompt_sent
    assert "_FACTORY00001D01M13" in prompt_sent
