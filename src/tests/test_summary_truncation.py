"""
Tests for the summary-truncation safety net (_finalize_complete_summary)
and its wiring into generate_response(), addressing the reported bug:
AI-generated summaries occasionally ended mid-sentence (e.g. "...
indicating that VTL") because the underlying LLM call hit its
num_predict token cap.
"""
from unittest.mock import patch

from llm.assistant import _finalize_complete_summary, generate_response


# _finalize_complete_summary unit tests

def test_drops_trailing_incomplete_sentence_keeps_complete_ones():
    text = (
        "The availability of VTL-1 was 93.74%, which is higher than "
        "VTL-2's 86.15% availability. This indicates VTL-1 had "
        "less downtime during the period. Indicating that VTL"
    )
    result = _finalize_complete_summary(text)
    assert result.endswith(".")
    assert "Indicating that VTL" not in result
    assert "less downtime during the period." in result


def test_reported_bug_example_is_never_shown_verbatim():
    truncated = (
        "The availability of VTL-1 was 93.74%, which is higher than "
        "VTL-2's 86.15% availability, indicating that VTL"
    )
    result = _finalize_complete_summary(truncated)
    # Must never end on the bare, dangling machine-name fragment.
    assert not result.endswith("VTL")
    assert not result.endswith("VTL")
    # Whatever remains must read as a finished sentence/clause.
    assert result == "" or result[-1] in ".!?"


def test_already_complete_text_is_unchanged():
    text = "VTL-1 had 93.74% availability. It outperformed VTL-2."
    assert _finalize_complete_summary(text) == text


def test_empty_and_none_input_are_safe():
    assert _finalize_complete_summary("") == ""
    assert _finalize_complete_summary(None) == ""


def test_single_incomplete_sentence_falls_back_to_clause_boundary():
    # No earlier complete sentence to fall back on at all.
    text = "The availability of VTL-1 was 93.74%, which is higher than"
    result = _finalize_complete_summary(text)
    assert result.endswith(".")
    assert not result.rstrip(".").endswith(("was", "than", "which", "is"))


# Wiring test: generate_response() must never return a truncated summary,
# even when the mocked LLM itself returns text cut off mid-sentence.

@patch("llm.assistant.ask_llm")
def test_generate_response_repairs_llm_truncation(mock_ask_llm):
    mock_ask_llm.return_value = (
        "The availability of VTL-1 was 93.74%, which is higher than "
        "VTL-2's 86.15% availability, indicating that VTL"
    )
    raw_data = {
        "data": [
            {"machine_id": "_FACTORY00001D01M13", "availability": 93.74},
            {"machine_id": "_FACTORY00001D01M16", "availability": 86.15},
        ]
    }
    summary, _recs = generate_response(
        "compare_machine_analytics",
        {},
        raw_data,
        user_query="Compare VTL-1 and VTL-2 availability",
    )
    assert not summary.endswith("VTL")
    assert not summary.endswith("VTL")
    # the deterministic comparison ends with its complete table row (never a cut-off sentence)
    assert summary == "" or summary.rstrip()[-1] in ".!?|"
