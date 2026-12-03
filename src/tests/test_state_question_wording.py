"""Test run 24 Nov 2026: "Show me all machines that are in alarm" asked for a reporting period (routed to the alarm
history) because the current-state pattern only knew a few word orders. Any present-tense wording of "machines in
<state>" is the live status, filtered to the named states; past, dated and measure wordings are not."""
from unittest.mock import patch

import pytest


def _select(query):
    from llm.function_selector import _current_state_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]):
        return _current_state_selection(query)


@pytest.mark.parametrize("query,states", [
    ("Show me all machines that are in alarm.", ["ALARM"]),
    ("Show me all machines in alarm", ["ALARM"]),
    ("Which machines are in alarm?", ["ALARM"]),
    ("Are any machines in alarm?", ["ALARM"]),
    ("machines currently in alarm", ["ALARM"]),
    ("list the machines which are currently in an alarm", ["ALARM"]),
    ("show all alarm machines", ["ALARM"]),
    ("Give me the machines that are currently offline", ["OFFLINE"]),
    ("how many of the machines are offline", ["OFFLINE"]),
    ("Can you list the machines which are idle right now", ["IDLE"]),
    ("show me the idle machines", ["IDLE"]),
    ("Which machines are in alarm or offline?", ["ALARM", "OFFLINE"]),
    ("machines that are idle or in alarm", ["IDLE", "ALARM"]),
    ("Which machines are running and idle right now", ["WORKING", "IDLE"]),
])
def test_present_state_wordings_are_live_status_filtered_to_the_states(query, states):
    sel = _select(query)
    assert sel["function"] == "get_current_machine_status"
    assert sel["arguments"]["states"] == states


@pytest.mark.parametrize("query,flag", [
    ("List all the machines that are stopped", "only_stopped"),
    ("which machines are currently stopped", "only_stopped"),
    ("tell me which machines are running", "only_running"),
])
def test_running_and_stopped_wordings_keep_their_flags(query, flag):
    sel = _select(query)
    assert sel["function"] == "get_current_machine_status"
    assert sel["arguments"].get(flag) is True


@pytest.mark.parametrize("query", [
    "Show me the alarm history of all machines",
    "which machines were in alarm yesterday",
    "which machines are idle last week",
    "machines in alarm last month",
    "machine running hours",
    "which machines are producing the most parts",
    "alarm count of machines",
])
def test_past_dated_and_measure_wordings_are_not_live_status(query):
    assert _select(query) is None


def test_one_named_machine_keeps_its_full_status():
    from llm.function_selector import _current_state_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=["VC-38"]):
        sel = _current_state_selection("is machine VC-38 idle right now")
    assert sel["arguments"] == {"machine_id": "VC-38"}
