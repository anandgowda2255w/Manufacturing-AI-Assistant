from unittest.mock import patch

from llm import function_selector
from llm import assistant


def test_current_status_routes_to_live_tool_without_dates():
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M13"]), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("LLM router should not reroute current status")):
        selected = function_selector.select_function("What is the current status of _FACTORY00001D01M13?")
    assert selected["function"] == "get_current_machine_status"
    assert selected["arguments"] == {"machine_id": "_FACTORY00001D01M13"}


def test_multiple_current_status_and_active_alarm_routing():
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M13", "_FACTORY00001D01M16"]), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("LLM router should not reroute current alarms")):
        selected = function_selector.select_function("Show current active alarms for _FACTORY00001D01M13 and _FACTORY00001D01M16")
    assert selected["function"] == "get_current_machine_status"
    assert selected["arguments"] == {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "only_alarms": True}


def test_factory_data_style_underscore_ids_are_resolved_from_configured_catalogue():
    machines = [{"machine_id": "_FACTORY00001D01M01", "machine_name": "TC-6"}]
    resolver = type("Resolver", (), {
        "all_machines": lambda self: machines,
        "id_from_name_or_id": lambda self, value: (None, []),
    })()
    query = "What is the current status of machine _FACTORY00001D01M01?"
    with patch.object(function_selector, "get_resolver", return_value=resolver), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("must select current status")):
        selected = function_selector.select_function(query)
    assert selected["function"] == "get_current_machine_status"
    assert selected["arguments"]["machine_id"] == "_FACTORY00001D01M01"


def test_exact_screenshot_current_alarm_query_uses_current_provider():
    machines = [{"machine_id": "_FACTORY00001D01M01", "machine_name": "TC-6"}]
    resolver = type("Resolver", (), {
        "all_machines": lambda self: machines,
        "id_from_name_or_id": lambda self, value: (None, []),
    })()
    query = "Show the current active alarms for machine _FACTORY00001D01M01."
    with patch.object(function_selector, "get_resolver", return_value=resolver), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("must select current alarms")):
        selected = function_selector.select_function(query)
    assert selected["function"] == "get_current_machine_status"
    assert selected["arguments"] == {"machine_id": "_FACTORY00001D01M01", "only_alarms": True}


def test_historical_alarm_and_downtime_are_not_current_state():
    for query, function in (("Show alarm history for _FACTORY00001D01M13", "get_machine_alarm_history"),
                            ("Show total downtime for _FACTORY00001D01M13", "get_machine_downtime")):
        expected = {"route_type": "FUNCTION_CALL", "function": function,
                    "arguments": {"machine_id": "_FACTORY00001D01M13"}}
        with patch.object(function_selector, "route_query", return_value=expected), \
             patch.object(function_selector, "get_resolver") as resolver, \
             patch.object(function_selector, "_validate_machine_params", side_effect=lambda f, a: a):
            resolver.return_value.all_machines.return_value = [{"machine_id": "_FACTORY00001D01M13"}]
            resolver.return_value.id_from_name_or_id.return_value = (None, [])
            selected = function_selector.select_function(query)
        assert selected["function"] == function


def test_current_status_checks_single_and_every_machine_in_multi_request():
    with patch.object(assistant, "_is_authorized", side_effect=lambda user, mid: mid != "_FACTORY00001D01M16"), \
         patch.object(assistant, "_audit_chatbot"):
        assert assistant._validate_machine_authorization(
            "get_current_machine_status", {"machine_id": "_FACTORY00001D01M13"}, "user"
        ) is None
        denied = assistant._validate_machine_authorization(
            "get_current_machine_status", {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]}, "user"
        )
    assert "_FACTORY00001D01M16" in denied


def test_explicit_single_machine_scope_drops_contaminating_fleet_ids():
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"}):
        single = assistant._apply_ranking_authorization_scope(
            "get_current_machine_status",
            {"machine_id": "_FACTORY00001D01M13", "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"]}, "user")
        fleet = assistant._apply_ranking_authorization_scope(
            "get_current_machine_status", {"only_stopped": True}, "user")
    assert single == {"machine_id": "_FACTORY00001D01M13"}
    assert fleet["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"]


def test_erp_order_without_machine_filter_does_not_inherit_authorized_fleet():
    with patch("backend.authorization.get_authorized_machine_ids",
               side_effect=AssertionError("ERP request without a machine filter must stay unscoped here")):
        result = assistant._apply_ranking_authorization_scope(
            "get_production_order_progress", {"machine_ids": None, "latest": True}, "user")
    assert result == {"machine_ids": None, "latest": True}



import pytest  # noqa: E402

from llm.entity_vocabulary import correct_query_terms  # noqa: E402


@pytest.mark.parametrize("query,states", [
    ("Which machines are in alarm?", ["ALARM"]),
    ("Which machines are in alarm or offline?", ["ALARM", "OFFLINE"]),
    ("machines in alarm", ["ALARM"]),
    ("list machines on alarm", ["ALARM"]),
])
def test_machines_in_alarm_is_answered_from_current_status_without_a_period(query, states):
    # Review 20 Nov 2026: "Which machines are in alarm?" opened the period picker (it went to alarm history).
    # Same path as the assistant: typo correction first, then selection - no LLM, no period asked.
    with patch.object(function_selector, "extract_machine_mentions", return_value=[]), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("must not need the LLM router")):
        selected = function_selector.select_function(correct_query_terms(query))
    assert selected["function"] == "get_current_machine_status"
    assert selected["arguments"]["states"] == states
    assert not {"start_date", "end_date", "period"} & set(selected["arguments"])
