"""Review 20 Nov 2026: "Which machine are in alarm and idle" was split into a status part and a downtime part (no
cards), and "which machine are working and idle" listed all 25 running machines by name."""
import pytest

from llm import answer_builder as ab
from llm.function_selector import _current_state_selection
from llm.mixed_questions import states_only


@pytest.mark.parametrize("query", [
    "Which machine are in alarm and idle",
    "which machine are working and idle",
    "Which machines are idle and offline",
    "Which of HMC-2 and VC-9 are in alarm and idle",
])
def test_questions_naming_only_states_are_one_status_question(query):
    assert states_only(query)


@pytest.mark.parametrize("query", [
    "Which machines are in alarm and OEE of HMC-2 yesterday",
    "OEE of HMC-2 and alarms of TC-28",
    "status of HMC-2 and VC-9",
    "downtime and idle machines",
    "alarm and idle machines on 18-11-2026",
])
def test_a_measure_or_a_period_keeps_the_normal_split(query):
    assert not states_only(query)


def test_alarm_and_idle_selects_current_status_with_both_states(monkeypatch):
    monkeypatch.setattr("llm.function_selector.extract_machine_mentions", lambda *a, **k: [])
    sel = _current_state_selection("Which machine are in alarm and idle")
    assert sel["function"] == "get_current_machine_status"
    assert sel["arguments"]["states"] == ["ALARM", "IDLE"]


def test_alarm_and_idle_is_not_answered_as_a_mixed_question():
    from llm.question_choices import _mixed_plan
    assert _mixed_plan("Which machine are in alarm and idle") is None


def _rows(states_and_reasons):
    return [{"machine_id": f"M{i}", "machine_name": f"MC-{i}", "status": "SUCCESS", "state": state,
             "downtime_name": reason}
            for i, (state, reason) in enumerate(states_and_reasons)]


def test_many_running_machines_are_counted_not_listed():
    rows = _rows([("WORKING", None)] * 25 + [("IDLE", "Setting Time(M2)")])
    text = ab.status_filter_answer(rows, str, "states", checked=37, states=["WORKING", "IDLE"])
    assert "- Running (25): listed in the table below" in text
    assert "MC-0," not in text and "MC-24" not in text
    assert "- Idle (1): MC-25 (Setting Time(M2))" in text


def test_many_idle_machines_are_grouped_by_reason_largest_first():
    rows = _rows([("IDLE", "Machine Cleaning")] * 3 + [("IDLE", "Wait for Material(M5)")] * 2
                 + [("IDLE", None), ("IDLE", "Tool Change(M1)")])
    text = ab.status_filter_answer(rows, str, "states", checked=37, states=["IDLE"])
    assert "- Idle (7), by reason:" in text
    lines = text.splitlines()
    reasons = [ln.strip() for ln in lines if ln.startswith("  - ")]
    assert reasons == ["- Machine Cleaning (3): MC-0, MC-1, MC-2",
                       "- Wait for Material(M5) (2): MC-3, MC-4",
                       "- Tool Change(M1) (1): MC-6",
                       "- No reason entered (1): MC-5"]


def test_alarm_machines_are_always_named_with_their_code():
    rows = [{"machine_id": f"M{i}", "machine_name": f"MC-{i}", "status": "SUCCESS", "state": "ALARM",
             "alarm_code": str(900 + i)} for i in range(8)]
    text = ab.status_filter_answer(rows, str, "states", checked=37, states=["ALARM"])
    assert "MC-0 (alarm 900)" in text and "MC-7 (alarm 907)" in text


def test_running_only_question_with_many_machines_points_to_the_table():
    rows = _rows([("WORKING", None)] * 10)
    text = ab.status_filter_answer(rows, str, "running", checked=37)
    assert "Every machine is listed in the table below." in text and "MC-3" not in text
