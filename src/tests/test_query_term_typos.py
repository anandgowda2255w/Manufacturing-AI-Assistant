"""Typo correction of measure/analysis words never rewrites words that are already spelt correctly."""
import pytest

from llm.entity_vocabulary import correct_query_terms


@pytest.mark.parametrize("query", [
    "Which machines are in alarm or offline?",
    "Which machines are in alarm?",
    "machines in alarm",
    "list machines on alarm",
])
def test_correct_words_next_to_a_vocabulary_term_are_left_alone(query):
    # "in alarm" once scored close to the variant "alarm" and became "alarm history", sending a current-status
    # question to the alarm-history analysis, which then asked for a period
    assert correct_query_terms(query) == query


@pytest.mark.parametrize("query,expected", [
    ("preventve measures for HMC-2", "preventive measures for HMC-2"),
    ("prodution of HMC-2", "production of HMC-2"),
    ("downtme of TC-28", "downtime of TC-28"),
])
def test_real_typos_are_still_corrected(query, expected):
    assert correct_query_terms(query) == expected
