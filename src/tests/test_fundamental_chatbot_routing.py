from datetime import date
from unittest.mock import patch

from llm import assistant, date_resolver, function_selector, machine_resolver
from tests.support import test_identities


DB = {"min_date": "2024-02-01", "max_date": "2026-10-29",
      "reference_date": "2026-10-30", "timezone": "Asia/Kolkata"}
MACHINES = [
    {"machine_id": "_FACTORY00001D01M01", "machine_name": "HMC-2"},
    {"machine_id": "_FACTORY00001D01M10", "machine_name": "VC-38"},
    {"machine_id": "_FACTORY00001D01M12", "machine_name": "VTL-4"},
]


def setup_function():
    machine_resolver._resolver = None


def _configured_registry(monkeypatch):
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: MACHINES)
    machine_resolver._resolver = machine_resolver.MachineResolver(refresh_seconds=0)


def _run_authenticated_pipeline(monkeypatch, query, machine_ids, result, *, db_range=DB, machine_ranges=None):
    """Exercise the chat entry point through authorized tool dispatch and response formatting."""
    _configured_registry(monkeypatch)
    user = test_identities.make_user("operator", machine_ids)
    calls = []

    def run_tool(name, arguments, **kwargs):
        calls.append((name, dict(arguments), kwargs))
        return result

    ranges = machine_ranges or {}
    with (patch.object(assistant, "classify_query", return_value={
              "intent": "manufacturing", "query_class": "MANUFACTURING_ANALYTICS"}),
          patch.object(assistant, "get_db_date_range", return_value=dict(db_range)),
          patch.object(assistant, "get_machine_db_date_range",
                       side_effect=lambda mid: ranges.get(mid, db_range)),
          patch.object(assistant, "_application_reference_date", return_value=date(2026, 10, 30)),
          patch.object(assistant, "execute_tool", side_effect=run_tool)):
        response = assistant.process_query_for_user(query, user["user_id"])
    return response, calls


def _screen_result(start, end, machine_rows, total, *, state="SUCCESS", shifts=None):
    machines = []
    for machine_id, machine_name, production in machine_rows:
        row = {"machine_id": machine_id, "machine_name": machine_name,
               "total_production": production,
               "daily_data": [{"date": start, "state": "SUCCESS"}],
               "shift_totals": []}
        if shifts and machine_id in shifts:
            row["shift_totals"] = shifts[machine_id]
        machines.append(row)
    return {"status": "success" if state == "SUCCESS" else "error", "state": state,
            "data": {"calculation_method": "production_screen",
                     "calculation_method_label": "FactoryDB Production-screen calculation",
                     "start_date": start, "end_date": end,
                     "total_production": total, "machines": machines,
                     "daily_data": [{"date": start, "state": "SUCCESS"}]}, "warnings": []}


def test_exact_question_1_runs_authenticated_machine_production_end_to_end(monkeypatch):
    mid = MACHINES[1]["machine_id"]
    query = "How many parts has VC-38 produced overall?"
    result = _screen_result("2025-01-12", "2026-08-21", [(mid, "VC-38", 42)], 42)
    response, calls = _run_authenticated_pipeline(
        monkeypatch, query, [mid], result,
        machine_ranges={mid: {"min_date": "2025-01-12", "max_date": "2026-08-21"}})

    assert len(calls) == 1 and calls[0][0] == "get_machine_production_summary"
    assert calls[0][1] == {"machine_id": mid, "start_date": "2025-01-12", "end_date": "2026-08-21",
                           "calculation_method": "production_screen"}
    assert calls[0][2]["user_id"]
    assert "**VC-38 produced 42 parts**" in response["summary"]
    assert response["error"] is False


def test_exact_question_2_resolves_complete_available_dataset_end_to_end(monkeypatch):
    mid = MACHINES[2]["machine_id"]
    query = "Show the total production of VTL-4 for the complete available dataset."
    result = _screen_result(DB["min_date"], DB["max_date"], [(mid, "VTL-4", 21)], 21)
    response, calls = _run_authenticated_pipeline(monkeypatch, query, [mid], result)

    assert calls[0][1]["start_date"] == DB["min_date"]
    assert calls[0][1]["end_date"] == DB["max_date"]
    assert "**VTL-4 produced 21 parts**" in response["summary"]
    assert response["needs_params"] is False


def test_exact_question_3_compares_both_authorized_machines_with_explicit_months(monkeypatch):
    first, second = MACHINES[0], MACHINES[1]
    query = "Compare the total production of HMC-2 and VC-38 from April 2025 to May 2025."
    result = {"status": "success", "state": "SUCCESS", "data": {
        "calculation_method": "production_screen", "calculation_method_label": "FactoryDB Production-screen calculation",
        "start_date": "2025-04-01", "end_date": "2025-05-31", "total_production": 29,
        "machines": [{"machine_id": first["machine_id"], "machine_name": first["machine_name"],
                       "total_production": 17},
                      {"machine_id": second["machine_id"], "machine_name": second["machine_name"],
                       "total_production": 12}]}, "warnings": []}
    response, calls = _run_authenticated_pipeline(monkeypatch, query,
                                                   [first["machine_id"], second["machine_id"]], result)

    assert calls, response
    args = calls[0][1]
    assert calls[0][0] == "get_production_summary"
    assert args["machine_ids"] == [first["machine_id"], second["machine_id"]]
    assert (args["start_date"], args["end_date"]) == ("2025-04-01", "2025-05-31")
    assert first["machine_name"] in response["summary"] and second["machine_name"] in response["summary"]
    assert "produced the most" in response["summary"]


def test_exact_question_4_production_trend_executes_as_volume_query(monkeypatch):
    mid = MACHINES[2]["machine_id"]
    query = "Show production trends for VTL-4 during April 2025."
    result = _screen_result("2025-04-01", "2025-04-30", [(mid, "VTL-4", 8)], 8)
    response, calls = _run_authenticated_pipeline(monkeypatch, query, [mid], result)

    assert calls[0][0] == "get_machine_production_summary"
    assert (calls[0][1]["start_date"], calls[0][1]["end_date"]) == ("2025-04-01", "2025-04-30")
    assert "**VTL-4 produced 8 parts**" in response["summary"]


def test_exact_question_5_uses_day_boundaries_and_default_record_period_without_asking(monkeypatch):
    mid = MACHINES[0]["machine_id"]
    query = ("Show production records for HMC-2 between 23 September 2025 "
             "and 28 October 2025.")
    response, calls = _run_authenticated_pipeline(monkeypatch, query, [mid], {})

    assert response.get("needs_params") is not True
    assert len(calls) == 1 and calls[0][0] == "get_production_output"
    args = calls[0][1]
    assert (args["start_date"], args["end_date"]) == ("2025-09-23", "2025-10-28")
    assert args["date_basis"] == "record_period"
    assert args["machine_ids"] == [mid]


def test_exact_question_6_uses_configured_shift_aggregates_and_generates_highest_shift(monkeypatch):
    mid = MACHINES[0]["machine_id"]
    query = "Which shift produced the most parts on HMC-2 during April 2025?"
    result = _screen_result("2025-04-01", "2025-04-30", [(mid, "HMC-2", 17)], 17,
        shifts={mid: [
            {"shift": "FactoryDB-configured first shift", "shift_id": 1, "production": 12,
             "covered_days": 30, "missing_days": 0},
            {"shift": "FactoryDB-configured second shift", "shift_id": 2, "production": 5,
             "covered_days": 30, "missing_days": 0},
        ]})
    response, calls = _run_authenticated_pipeline(monkeypatch, query, [mid], result)

    assert calls[0][0] == "get_machine_production_summary"
    # the user-facing wording drops the data system's brand, also from configured names shown to users
    assert "Highest-production shift: configured first shift (12 units)." in response["summary"]
    assert "which shift" not in response["summary"].lower()


def test_exact_question_7_executes_plant_summary_for_authorized_scope(monkeypatch):
    first, third = MACHINES[0], MACHINES[2]
    query = "Show a plant-wide production summary."
    result = _screen_result(DB["min_date"], DB["max_date"], [
        (first["machine_id"], first["machine_name"], 11),
        (third["machine_id"], third["machine_name"], 8),
    ], 19)
    response, calls = _run_authenticated_pipeline(
        monkeypatch, query, [first["machine_id"], third["machine_id"]], result)

    assert len(calls) == 1 and calls[0][0] == "get_production_summary"
    assert set(calls[0][1]["machine_ids"]) == {first["machine_id"], third["machine_id"]}
    assert calls[0][1]["start_date"] == DB["min_date"] and calls[0][1]["end_date"] == DB["max_date"]
    assert "**19 parts were produced** across 2 machine(s)" in response["summary"]
    assert first["machine_name"] in response["summary"] and third["machine_name"] in response["summary"]


def test_overall_machine_production_uses_machine_history_boundaries(monkeypatch):
    _configured_registry(monkeypatch)
    query = "How many parts has VC-38 produced overall?"
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_machine_production_summary"
    assert selected["arguments"]["machine_id"] == MACHINES[1]["machine_id"]
    assert selected["arguments"]["calculation_method"] == "production_screen"
    with patch.object(assistant, "get_machine_db_date_range", return_value={
            "min_date": "2025-01-12", "max_date": "2026-08-21", "source": "machinerealtimehistory"}):
        production_args = dict(selected["arguments"])
        scoped, error = assistant._machine_complete_dataset_range(
            query, production_args, DB, selected["function"])
    assert error is None
    assert production_args["start_date"] == "2025-01-12"
    assert production_args["end_date"] == "2026-08-21"
    assert scoped["min_date"] == "2025-01-12" and scoped["max_date"] == "2026-08-21"


def test_complete_available_dataset_phrase_is_resolved_without_date_clarification(monkeypatch):
    _configured_registry(monkeypatch)
    query = "Show the total production of VTL-4 for the complete available dataset."
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_machine_production_summary"
    resolved = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert resolved["start_date"] == DB["min_date"]
    assert resolved["end_date"] == DB["max_date"]
    assert date_resolver.resolve_date_range(
        query, DB["min_date"], DB["max_date"], reference_date=DB["reference_date"]
    ).resolution_type == "complete_dataset"


def test_explicit_machine_comparison_routes_machinewise_and_keeps_both_months(monkeypatch):
    _configured_registry(monkeypatch)
    query = "Compare the total production of HMC-2 and VC-38 from April 2025 to May 2025."
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_production_summary"
    assert selected["arguments"]["machine_ids"] == [MACHINES[0]["machine_id"], MACHINES[1]["machine_id"]]
    resolved = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (resolved["start_date"], resolved["end_date"]) == ("2025-04-01", "2025-05-31")


def test_production_trends_resolve_to_machine_production_volume(monkeypatch):
    _configured_registry(monkeypatch)
    query = "Show production trends for VTL-4 during April 2025."
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_machine_production_summary"
    assert selected["arguments"]["machine_id"] == MACHINES[2]["machine_id"]
    resolved = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (resolved["start_date"], resolved["end_date"]) == ("2025-04-01", "2025-04-30")


def test_output_records_without_named_axis_get_the_documented_default(monkeypatch):
    _configured_registry(monkeypatch)
    query = ("Show production records for HMC-2 between 23 September 2025 "
             "and 28 October 2025.")
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_production_output"
    assert selected["arguments"]["machine_ids"] == [MACHINES[0]["machine_id"]]
    resolved = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (resolved["start_date"], resolved["end_date"]) == ("2025-09-23", "2025-10-28")
    assert assistant._production_output_date_basis_prompt(selected["function"], resolved) is None
    assert assistant._default_production_method(selected["function"], resolved)["date_basis"] == "record_period"
    # an explicitly named axis is still honoured
    named = function_selector.select_function(query + " by planned date")
    assert assistant._default_production_method(
        named["function"], dict(named["arguments"]))["date_basis"] == "planned_date"


def test_highest_shift_production_question_uses_machine_shift_tool(monkeypatch):
    _configured_registry(monkeypatch)
    query = "Which shift produced the most parts on HMC-2 during April 2025?"
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_machine_production_summary"
    assert selected["arguments"]["machine_id"] == MACHINES[0]["machine_id"]
    assert selected["arguments"]["calculation_method"] == "production_screen"
    resolved = assistant._resolve_dates_from_query(query, selected["arguments"], DB)
    assert (resolved["start_date"], resolved["end_date"]) == ("2025-04-01", "2025-04-30")
    answer, _ = assistant.generate_response("get_machine_production_summary", resolved, {
        "state": "SUCCESS", "data": {"calculation_method": "production_screen",
            "machine_id": MACHINES[0]["machine_id"], "machine_name": "HMC-2",
            "start_date": resolved["start_date"], "end_date": resolved["end_date"],
            "total_production": 17, "daily_data": [{"date": "2025-04-01"}],
            "shift_totals": [
                {"shift": "Configured Shift X", "shift_id": 1, "production": 12,
                 "covered_days": 1, "missing_days": 0},
                {"shift": "Configured Shift Y", "shift_id": 2, "production": 5,
                 "covered_days": 1, "missing_days": 0},
            ]}, "warnings": []}, query)
    assert "Highest-production shift: Configured Shift X (12 units)." in answer


def test_plant_wide_production_routes_to_authorized_scope_and_has_factual_summary(monkeypatch):
    _configured_registry(monkeypatch)
    query = "Show a plant-wide production summary."
    selected = function_selector.select_function(query)
    assert selected["function"] == "get_production_summary"
    args = assistant._apply_undated_period_default(selected["function"], selected["arguments"], query, DB)
    assert (args["start_date"], args["end_date"]) == (DB["min_date"], DB["max_date"])
    with patch("backend.authorization.get_authorized_machine_ids", return_value={
            MACHINES[0]["machine_id"], MACHINES[2]["machine_id"]}):
        scoped = assistant._apply_ranking_authorization_scope(selected["function"], args, "operator-1")
    assert set(scoped["machine_ids"]) == {MACHINES[0]["machine_id"], MACHINES[2]["machine_id"]}

    data = {"calculation_method": "production_screen", "start_date": args["start_date"],
            "end_date": args["end_date"], "total_production": 19, "machines": [
                {"machine_id": MACHINES[0]["machine_id"], "machine_name": "HMC-2",
                 "total_production": 11, "daily_data": [{"state": "SUCCESS"}]},
                {"machine_id": MACHINES[2]["machine_id"], "machine_name": "VTL-4",
                 "total_production": 8, "daily_data": [{"state": "SUCCESS"}]},
            ]}
    summary, _ = assistant.generate_response(selected["function"], args,
                                               {"state": "SUCCESS", "data": data}, query)
    assert "**19 parts were produced** across 2 machine(s)" in summary
    assert "HMC-2" in summary and "VTL-4" in summary
