"""Several measures in one question (2026-11-16): "production and downtime of HMC-2 last week" runs each measure's
own function for the same machine and period and combines the answers into one reply."""
from unittest.mock import patch

import pytest

from llm import assistant
from llm import conversation_context as cc
from llm import multi_measure as mm
from tests.support.test_identities import make_user


@pytest.mark.parametrize("query,measures", [
    ("What is the production and downtime of hmc-2 last week", ["production", "downtime"]),
    ("OEE, downtime and rejections for VC-9 yesterday", ["oee", "downtime", "rejection"]),
    ("rejection rate and oee of hmc-2 last month", ["rejection", "oee"]),
    ("alarms and downtime of hmc-2 today", ["alarms", "downtime"]),
    ("how many parts were rejected by HMC-2", []),                    # one measure
    ("production of HMC-2 last week", []),
    ("compare production and downtime of hmc-2 and vc-9", []),       # comparison keeps its own handling
    ("which machine has the highest downtime and oee", []),          # ranking
    ("shift-wise production and downtime of hmc-2", []),
    ("production downtime hmc-2", []),                               # not a list joined by and / ,
])
def test_measure_lists_are_recognised_only_when_joined(query, measures):
    assert mm.measures_in(query) == measures


def test_each_measure_is_asked_on_its_own():
    q = "What is the production and downtime of hmc-2 last week"
    assert mm.narrowed_query(q, "production") == "What is the production of hmc-2 last week"
    assert mm.narrowed_query(q, "downtime") == "What is the downtime of hmc-2 last week"


def _fake_execute(function_name, arguments, user_query="", on_token=None, db_range=None, pre_validated=False,
                  user_id=None):
    if "_also_functions" in arguments:
        return assistant._execute_measure_list(function_name, arguments, user_query, db_range, pre_validated, user_id)
    return {"intent": "manufacturing", "reply": f"{function_name} answer for: {user_query}<!--details-->{function_name} notes",
            "function_name": function_name, "arguments": arguments, "raw_data": {"data": {"value": 1}},
            "recommendations": [], "follow_ups": [], "pending_state": None, "error": False}


def test_pending_request_runs_every_measure_once_the_period_is_given():
    user = make_user("operator", ("_FACTORY00001D01M13",))["user_id"]
    args = {"machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-12", "end_date": "2026-11-12",
            "_also_functions": ["calculate_oee"]}
    with patch.object(assistant, "_execute_and_respond", side_effect=_fake_execute):
        out = assistant._execute_measure_list("get_machine_downtime", args, "Give me downtime and OEE of _FACTORY00001D01M13",
                                              None, False, user)
    assert out["function_name"] == "multi_analytics_call"
    assert [c["function"] for c in out["raw_data"]["calls"]] == ["get_machine_downtime", "calculate_oee"]
    assert out["arguments"] == {"machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-12", "end_date": "2026-11-12",
                                "measures": ["Downtime", "OEE"]}
    from dashboard.ui import analysis_label
    with patch("dashboard.ui._label_machines", return_value="HMC-2"):
        assert analysis_label(out["function_name"], out["arguments"]) == "Downtime & OEE — HMC-2"
    main, details = out["reply"].split("<!--details-->")
    assert main.startswith("**Downtime**") and "**OEE**" in main and "for: Give me OEE of _FACTORY00001D01M13" in main
    assert "get_machine_downtime notes" in details and "calculate_oee notes" in details


def test_a_failed_measure_still_shows_the_others():
    def execute(function_name, arguments, *a, **k):
        if function_name == "calculate_oee":
            return {"reply": "⚠️ No data", "function_name": "calculate_oee", "raw_data": None, "error": True}
        return _fake_execute(function_name, arguments, *a, **k)
    with patch.object(assistant, "_execute_and_respond", side_effect=execute):
        out = assistant._execute_measure_list("get_machine_downtime", {
            "machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-12", "end_date": "2026-11-12",
            "_also_functions": ["calculate_oee"]}, "downtime and OEE of _FACTORY00001D01M13", None, False, None)
    assert [c["function"] for c in out["raw_data"]["calls"]] == ["get_machine_downtime"]
    assert "**OEE**\n\n⚠️ No data" in out["reply"]


def test_followup_after_a_combined_answer_repeats_every_measure():
    result = {"function_name": "multi_analytics_call",
              "arguments": {"machine_id": "M1", "start_date": "2026-11-15", "end_date": "2026-11-15"},
              "raw_data": {"calls": [{"function": "get_machine_production_summary"},
                                     {"function": "get_machine_downtime"}]}}
    history = [{"role": "user", "content": "x"}, {"role": "assistant", "content": "x", "result": result}]
    day = cc.relative_period_followup("and for the day before?", history, False)
    assert day["function"] == "get_machine_production_summary"
    assert day["arguments"] == {"machine_id": "M1", "_also_functions": ["get_machine_downtime"],
                                "start_date": "2026-11-14", "end_date": "2026-11-14"}


def test_dated_production_followup_keeps_its_period():
    """'and for the day before?' after a production answer used to switch to the machine's whole history."""
    args = {"machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-14", "end_date": "2026-11-14"}
    with patch.object(assistant, "get_machine_db_date_range") as whole_history:
        _, error = assistant._machine_complete_dataset_range(
            "and for the day before?", args, {"min_date": "2023-01-01", "max_date": "2026-11-16"},
            "get_machine_production_summary")
    whole_history.assert_not_called()
    assert error is None and args["start_date"] == "2026-11-14"
