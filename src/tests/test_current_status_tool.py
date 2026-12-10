from unittest.mock import patch

from factory_data.results import DataClass, Result, Status
from backend import function_registry


def test_current_status_tool_returns_known_and_unknown_states_without_dates():
    current = Result.success({"machine_id": "_FACTORY00001D01M13", "status_code": "11", "state": "WORKING",
                              "last_history_timestamp": "2026-10-01T10:00:00", "is_current": True}, data_class=DataClass.CURRENT)
    unknown = Result.success({"machine_id": "_FACTORY00001D01M16", "status_code": "77", "state": "UNKNOWN",
                              "is_current": True}, data_class=DataClass.CURRENT)
    with patch.object(function_registry, "get_all_machine_statuses", return_value={"_FACTORY00001D01M13": current, "_FACTORY00001D01M16": unknown}):
        result = function_registry.get_current_machine_status(machine_ids=["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    assert result["count"] == 2
    assert result["data"][0]["state"] == "WORKING"
    assert result["data"][0]["last_update"] == "2026-10-01T10:00:00"
    assert result["data"][1]["state"] == "UNKNOWN"
    assert "start_date" not in result["data"][0]


def test_filtered_current_status_keeps_unavailable_rows_indeterminate():
    unavailable = Result.unavailable("Live source unavailable", reason_code="SOURCE_UNAVAILABLE")
    idle = Result.success({"machine_id": "_FACTORY00001D01M16", "state": "IDLE", "status_code": "12"},
                          data_class=DataClass.CURRENT)
    with patch.object(function_registry, "get_all_machine_statuses", return_value={"_FACTORY00001D01M13": unavailable, "_FACTORY00001D01M16": idle}):
        result = function_registry.get_current_machine_status(machine_ids=["_FACTORY00001D01M13", "_FACTORY00001D01M16"], only_stopped=True)
    assert [row["machine_id"] for row in result["data"]] == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]
    assert result["indeterminate_count"] == 1


def _ok(mid, state, **extra):
    return Result.success({"machine_id": mid, "state": state, "is_current": True, **extra},
                          data_class=DataClass.CURRENT)


def test_stopped_filter_counts_idle_alarm_offline_and_reports_total_checked():
    statuses = {"M1": _ok("M1", "WORKING"), "M2": _ok("M2", "IDLE"), "M3": _ok("M3", "ALARM"),
                "M4": _ok("M4", "OFFLINE"), "M5": Result.unavailable("down", reason_code="SOURCE_UNAVAILABLE")}
    with patch.object(function_registry, "get_all_machine_statuses", return_value=statuses):
        result = function_registry.get_current_machine_status(machine_ids=list(statuses), only_stopped=True)
    assert [r["machine_id"] for r in result["data"]] == ["M2", "M3", "M4", "M5"]
    assert result["checked_count"] == 5 and result["filter"] == "stopped"


def test_running_filter_keeps_only_working_and_indeterminate():
    statuses = {"M1": _ok("M1", "WORKING"), "M2": _ok("M2", "ALARM"),
                "M3": Result.unavailable("down", reason_code="SOURCE_UNAVAILABLE")}
    with patch.object(function_registry, "get_all_machine_statuses", return_value=statuses):
        result = function_registry.get_current_machine_status(machine_ids=list(statuses), only_running=True)
    assert [r["machine_id"] for r in result["data"]] == ["M1", "M3"]
    assert result["filter"] == "running"


def test_stopped_answer_counts_against_all_checked_and_separates_unconfirmed():
    from llm.assistant import generate_response
    rows = [{"machine_id": "M2", "status": "SUCCESS", "state": "IDLE", "downtime_name": "No operator"},
            {"machine_id": "M3", "status": "SUCCESS", "state": "ALARM", "alarm_code": "1024"},
            {"machine_id": "M4", "status": "SUCCESS", "state": "OFFLINE"},
            {"machine_id": "M5", "status": "STALE", "state": None}]
    reply, _ = generate_response("get_current_machine_status", {"only_stopped": True},
                                 {"status": "success", "data": rows, "checked_count": 37, "filter": "stopped"},
                                 "Which machines are stopped right now?")
    assert "3 of 37 machines are stopped" in reply
    assert "All" not in reply
    assert "Idle (1)" in reply and "No operator" in reply
    assert "In alarm (1)" in reply and "alarm 1024" in reply
    assert "Offline (1)" in reply
    assert "1 more could not be confirmed" in reply


def test_stopped_answer_with_no_stopped_machines_is_not_no_data():
    from llm.assistant import generate_response
    reply, _ = generate_response("get_current_machine_status", {"only_stopped": True},
                                 {"status": "success", "data": [], "checked_count": 37, "filter": "stopped"},
                                 "Which machines are stopped right now?")
    assert "None of the 37 machines is confirmed stopped" in reply


def test_which_machines_running_routes_to_running_filter():
    from llm.function_selector import _current_state_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]):
        running = _current_state_selection("Which machines are running right now?")
        stopped = _current_state_selection("Which machines are stopped right now?")
    assert running["arguments"].get("only_running") and not running["arguments"].get("only_stopped")
    assert stopped["arguments"].get("only_stopped") and not stopped["arguments"].get("only_running")


def test_current_alarm_filter_retains_verified_clear_and_indeterminate_machines():
    clear = Result.success({"machine_id": "_FACTORY00001D01M13", "state": "WORKING", "is_current": True}, data_class=DataClass.CURRENT)
    stale = Result.success({"machine_id": "_FACTORY00001D01M16", "state": "WORKING", "is_current": False}, data_class=DataClass.CURRENT)
    unavailable = Result.unavailable("current source unavailable", reason_code="SOURCE_UNAVAILABLE")
    with patch.object(function_registry, "get_all_machine_statuses",
                      return_value={"_FACTORY00001D01M13": clear, "_FACTORY00001D01M16": stale, "_FACTORY00001D01M18": unavailable}):
        result = function_registry.get_current_machine_status(
            machine_ids=["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"], only_alarms=True)
    rows = {row["machine_id"]: row for row in result["data"]}
    assert set(rows) == {"_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"}
    assert rows["_FACTORY00001D01M13"]["alarm_assessment"] == "NONE_RECORDED"
    assert rows["_FACTORY00001D01M16"]["alarm_assessment"] == "UNKNOWN"
    assert rows["_FACTORY00001D01M18"]["alarm_assessment"] == "UNKNOWN"


def test_current_alarm_is_deterministic_and_alarm_history_avoids_health_inference():
    from llm.assistant import generate_response

    clear_reply, _ = generate_response("get_current_machine_status", {"only_alarms": True},
                                       {"data": [{"machine_id": "_FACTORY00001D01M13", "alarm_assessment": "NONE_RECORDED"}]})
    assert "no active alarm" in clear_reply.lower()
    history_reply, _ = generate_response("get_machine_alarm_history", {"start_date": "2025-01-01",
                                                                          "end_date": "2025-01-31"},
                                         {"data": {"machine_id": "_FACTORY00001D01M13", "alarm_count": 3, "counting_unit": "groups",
                                                   "by_code": [{"alarm_code": "A7", "episodes": 2,
                                                                "duration_seconds": 30}]}})
    assert "3 recorded alarm groups" in history_reply
    assert "A7" in history_reply and "2 groups" in history_reply and "00:00:30" in history_reply
    assert "normal parameters" not in history_reply.lower()
    assert "operating" not in history_reply.lower()
