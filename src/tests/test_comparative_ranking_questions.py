"""Comparative ranking questions (1 Dec 2026): "Which machine produced less parts yesterday" answered "Machine 'produced'
does not exist", and "Which produced less parts yesterday" went to the LLM router on every ask (51 s and no answer when
Groq rate-limited it). Both are rankings across machines, recognised without the router."""
import pytest

from llm import analytics_patterns
from llm.function_selector import _explicit_machine_reference_tokens, _is_machine_ranking_question, ranking_order_from_words


def _no_machines(text, allow_fallback_span=True):
    return []


@pytest.mark.parametrize("question, metric, order", [
    ("Which machine produced less parts yesterday", "production", "asc"),
    ("Which produced less parts yesterday", "production", "asc"),
    ("which machine produced more parts yesterday", "production", "desc"),
    ("which machine produced fewer parts yesterday", "production", "asc"),
    ("which machine had lower downtime yesterday", "downtime", "asc"),
    ("which machine had more downtime yesterday", "downtime", "desc"),
    ("which machine made the least parts yesterday", "production", "asc"),
])
def test_comparatives_across_machines_are_rankings(question, metric, order):
    out = analytics_patterns.select(question, _no_machines)
    assert out["function"] == "rank_machines_by_metric"
    assert (out["arguments"]["metric"], out["arguments"]["order"]) == (metric, order)
    assert ranking_order_from_words(question) == order


def test_more_than_a_number_is_not_a_ranking():
    assert analytics_patterns.select("which machine produced more than 500 parts yesterday", _no_machines) is None
    assert not _is_machine_ranking_question("which machine produced more than 500 parts yesterday")


def test_the_word_after_which_machine_is_never_a_machine_name():
    assert _explicit_machine_reference_tokens("Which machine produced less parts yesterday") == []
    assert _explicit_machine_reference_tokens("which machine had the most downtime") == []
    assert _explicit_machine_reference_tokens("the machine produced 14 parts") == []


def test_a_named_unknown_machine_is_still_kept_for_its_error():
    assert _explicit_machine_reference_tokens("production of machine XYZ-99 yesterday") == ["XYZ-99"]


def test_which_one_is_left_to_the_follow_up_rules():
    """"Which one has higher downtime?" after a comparison means the compared machines, not a plant-wide ranking."""
    assert analytics_patterns.select("Which one has higher downtime?", _no_machines) is None
