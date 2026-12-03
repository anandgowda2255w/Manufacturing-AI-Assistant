"""Review of the 1 Dec 2026 log.

"What are the machines present" was answered as out of scope: it now lists every machine the user may see from their
live status. "What are the downtime reasons for the same" after "among them which had the lowest downtime" (STAR and
STAR-02) showed STAR only: "the same", "them" and "both" after an answer about a set of machines now cover each
machine of that set; "its" / "that machine" still mean the machine ranked first."""
import pytest

from llm.conversation_context import pronoun_followup
from llm.function_selector import _machine_list_selection, select_function

STAR, STAR02, CY52 = "_DIGIFAC00001D01M06", "_DIGIFAC00001D01M02", "_DIGIFAC00001D01M41"
DAY = {"start_date": "2026-11-30", "end_date": "2026-11-30"}


# ---- the machine list ----

@pytest.mark.parametrize("question", [
    "what are the machines present ", "What are the machines present?", "which machines are there",
    "what machines do we have", "list all machines", "show me all the machines", "list of machines", "machine list",
    "how many machines are there", "can you list the machines available", "what are the machines in the plant",
    "Hlo, what are the machines present",
])
def test_which_machines_exist_is_their_live_status(question):
    out = select_function(question)
    assert out["function"] == "get_current_machine_status"
    assert out["arguments"] == {"machine_ids": None}


@pytest.mark.parametrize("question", [
    "which machines are in alarm", "list all machines with downtime", "show all machines status",
    "how many machines are running", "what machines had downtime yesterday", "what are the machines present yesterday",
    "list all machines oee",
])
def test_a_metric_state_or_period_is_not_a_machine_list(question):
    assert _machine_list_selection(question) is None


# ---- "the same" after an answer about a set of machines ----

def _ranking_turn(scope_ids, scope="subset"):
    data = {"scope": scope, "scope_machine_ids": scope_ids, "top": {"machine_id": STAR},
            "ranking": [{"machine_id": STAR}, {"machine_id": STAR02}]}
    return [{"role": "user", "content": "among them which had a lowest downtime"},
            {"role": "assistant", "content": "...", "result": {
                "function_name": "rank_machines_by_metric",
                "arguments": {"metric": "downtime", "order": "asc", "machine_ids": scope_ids, **DAY},
                "raw_data": {"status": "success", "data": data}}}]


def _machines(selection):
    args = selection["arguments"]
    return [args["machine_id"]] + [c["arguments"]["machine_id"] for c in args.get("_also_functions") or []]


@pytest.mark.parametrize("question", [
    "what are the downtime reasons for the same", "downtime reasons for both", "show the downtime reasons for them",
    "what are their downtime reasons",
])
def test_the_same_after_a_ranking_among_named_machines_means_each_of_them(question):
    out = pronoun_followup(question, _ranking_turn([STAR02, STAR]), [])
    assert out["function"] == "get_machine_downtime"
    assert _machines(out) == [STAR, STAR02]                 # in the ranking's order: STAR had the least downtime
    assert (out["arguments"]["start_date"], out["arguments"]["end_date"]) == (DAY["start_date"], DAY["end_date"])


def test_its_after_a_ranking_still_means_the_machine_ranked_first():
    out = pronoun_followup("what are its downtime reasons", _ranking_turn([STAR02, STAR]), [])
    assert out["arguments"] == {"machine_id": STAR, **DAY}


def test_the_same_after_a_plant_ranking_still_means_the_machine_ranked_first():
    out = pronoun_followup("what are the downtime reasons for the same", _ranking_turn([], scope="plant"), [])
    assert out["arguments"] == {"machine_id": STAR, **DAY}


def test_the_same_after_a_comparison_covers_both_compared_machines():
    history = [{"role": "user", "content": "what is the oee of star and star-02 yesterday"},
               {"role": "assistant", "content": "...", "result": {
                   "function_name": "compare_machine_analytics", "arguments": {"machine_ids": [STAR, STAR02], **DAY}}}]
    out = pronoun_followup("what are the downtime reasons for the same", history, [])
    assert out["function"] == "get_machine_downtime"
    assert _machines(out) == [STAR, STAR02]


def test_a_new_machine_named_is_not_folded_into_the_set():
    assert pronoun_followup("downtime reasons for the same and CY-52", _ranking_turn([STAR02, STAR]), [CY52]) is None
