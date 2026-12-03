"""Past status ("yesterday's status of HMC-2", "status of all machines last week") is answered from the recorded
status history - time running, idle, in alarm and offline - never with the current state or another analysis."""
from unittest.mock import patch

import pytest

from dashboard.charts import build_detail_table
from llm import assistant
from llm.answer_builder import status_history_answer


@pytest.mark.parametrize("query", [
    "What was yesterday's status of _DIGIFAC00001D01M13?", "status of _DIGIFAC00001D01M13 last week", "Was _DIGIFAC00001D01M13 running on 2026-05-10?",
    "status of all machines yesterday", "machine status from 2026-05-01 to 2026-05-07",
])
def test_past_status_questions_select_status_history(query):
    selection = assistant._status_history_selection(query)
    assert selection and selection["function"] == "get_status_history"


@pytest.mark.parametrize("query", [
    "status of _DIGIFAC00001D01M13", "what is the current status of _DIGIFAC00001D01M13", "which machines are running right now",
    "OEE of _DIGIFAC00001D01M13 yesterday", "downtime of _DIGIFAC00001D01M13 last week",
])
def test_current_status_and_other_analyses_are_not_status_history(query):
    assert assistant._status_history_selection(query) is None


_ONE = {"start_date": "2026-11-16", "end_date": "2026-11-16", "machines": [
    {"machine_id": "M1", "machine_name": "HMC -2", "total_seconds": 86105, "partial": False,
     "seconds_by_state": {"WORKING": 45550, "IDLE": 36590, "ALARM": 3120, "OFFLINE": 845}}],
    "totals": {"WORKING": 45550, "IDLE": 36590, "ALARM": 3120, "OFFLINE": 845}, "total_seconds": 86105,
    "machines_without_records": [], "machines_failed": []}


def test_one_machine_answer_gives_time_and_share_per_state():
    text = status_history_answer(_ONE, "")
    assert text.startswith("**HMC -2 on 2026-11-16: running 12 h 39 min (53%), idle 10 h 10 min (42%), "
                           "in alarm 52 min (4%) and offline 14 min (1%).**")


def test_several_machines_answer_combines_and_names_the_leaders():
    two = dict(_ONE, machines=_ONE["machines"] + [dict(_ONE["machines"][0], machine_id="M2", machine_name="TC-28",
                                                        seconds_by_state={"WORKING": 20000, "IDLE": 66105})],
               totals={"WORKING": 65550, "IDLE": 102695, "ALARM": 3120, "OFFLINE": 845}, total_seconds=172210)
    text = status_history_answer(two, "", family="TC")
    assert text.startswith("**Combined status of the 2 TC machines on 2026-11-16:")
    assert "Running the most: HMC -2" in text and "idle the most: TC-28" in text


def test_the_table_lists_hours_and_shares_per_machine():
    df = build_detail_table("get_status_history", {"data": _ONE})
    row = df.iloc[0]
    assert row["Machine"] == "HMC -2" and row["Running (h)"] == 12.65 and row["Running (%)"] == 52.9
    assert row["Recorded (h)"] == 23.92


def test_status_history_reaches_the_backend_with_the_period(monkeypatch):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls = []
    with patch.object(assistant, "_execute_and_respond",
                      side_effect=lambda fn, args, *a, **k: calls.append((fn, dict(args))) or {"reply": "ok"}):
        assistant.process_query("What was the status of _DIGIFAC00001D01M13 on 2026-05-10?")
    fn, args = calls[0]
    assert fn == "get_status_history" and args["machine_id"] == "_DIGIFAC00001D01M13"
    assert (args["start_date"], args["end_date"]) == ("2026-05-10", "2026-05-10")


def test_the_chart_stacks_hours_per_state_per_machine():
    from dashboard.charts import get_chart_figure
    fig = get_chart_figure("get_status_history", {"data": _ONE})
    assert fig is not None and fig.layout.barmode == "stack"
    assert [t.name for t in fig.data] == ["Running", "Idle", "In alarm", "Offline"]
    running = fig.data[0]
    assert list(running.y) == ["HMC -2"] and list(running.x) == [12.65] and running.orientation == "h"
    assert get_chart_figure("get_status_history", {"data": {"machines": []}}) is None
