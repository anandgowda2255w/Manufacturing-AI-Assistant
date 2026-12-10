"""User feedback (2026-11-16): mixed state questions, "status of all machines", rejection-rate rankings and the
like-for-like ranking explanation."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from analytics import analytics_engine as ae
from factory_data.results import Result, Status
from factory_data.window import TimeWindow
from llm import answer_builder as ab


def _select(query):
    from llm.function_selector import _current_state_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]):
        return _current_state_selection(query)


@pytest.mark.parametrize("query,arguments", [
    ("Which machines are running and idle ryt now.", {"machine_ids": None, "states": ["WORKING", "IDLE"]}),
    ("Which machines are running or in alarm", {"machine_ids": None, "states": ["WORKING", "ALARM"]}),
    ("which machines are running ryt now", {"machine_ids": None, "only_running": True}),
    ("Which machines are in alarm or offline", {"machine_ids": None, "states": ["ALARM", "OFFLINE"]}),
    ("which machines are stopped", {"machine_ids": None, "only_stopped": True}),
    (". What is the status of all machines", {"machine_ids": None}),
    ("machine status", {"machine_ids": None}),
    ("what is the status of the plant", {"machine_ids": None}),
])
def test_current_state_questions(query, arguments):
    sel = _select(query)
    assert sel["function"] == "get_current_machine_status" and sel["arguments"] == arguments


@pytest.mark.parametrize("query", ["status of all machines last week", "downtime of all machines last week"])
def test_dated_questions_are_not_current_status(query):
    assert _select(query) is None


def test_running_and_idle_answer_lists_both_groups_in_the_asked_order():
    rows = [{"machine_id": f"M{i}", "machine_name": f"MC-{i}", "status": "SUCCESS", "state": s,
             "downtime_name": "Setting Time(M2)" if s == "IDLE" else None}
            for i, s in enumerate(["WORKING", "WORKING", "IDLE"])]
    text = ab.status_filter_answer(rows, str, "states", checked=37, states=["WORKING", "IDLE"])
    assert text.startswith("**3 of 37 machines are running or idle right now.**")
    assert text.index("- Running (2): MC-0, MC-1") < text.index("- Idle (1): MC-2 (Setting Time(M2))")


def _svc(rejected, produced, coverage=None):
    """Fake service: two machines, rejected quantities and production counts (optionally with counter coverage)."""
    def fan(values, key):
        return Result(Status.SUCCESS, {"machines": {
            mid: {"status": "SUCCESS", "reason_code": None,
                  "data": {key: v, **({"counter_quality": coverage[mid]} if coverage and key == "part_count" else {})}}
            for mid, v in values.items()}})
    return SimpleNamespace(repo=SimpleNamespace(), rejections=lambda ids, w: fan(rejected, "total_rejected"),
                           production=lambda ids, w, by_program=False: fan(produced, "part_count"))


def test_rejection_rate_is_rejected_over_produced_per_machine():
    w = TimeWindow(__import__("datetime").datetime(2026, 11, 9), __import__("datetime").datetime(2026, 11, 16))
    values, reasons = ae._metric_table(_svc({"A": 820, "B": 900}, {"A": 4887, "B": 9000}), ["A", "B"], w,
                                       ("rejection_rate",))
    assert values["A"]["rejection_rate"] == 16.78 and values["B"]["rejection_rate"] == 10.0
    assert not reasons
    # a machine with more rejects can still have the lower rate - the reason the quantity ranking misled
    assert values["B"]["rejection"] > values["A"]["rejection"]


def test_rejection_rate_is_withheld_when_the_production_count_has_gaps():
    w = TimeWindow(__import__("datetime").datetime(2026, 11, 9), __import__("datetime").datetime(2026, 11, 16))
    coverage = {"A": {"recorded_seconds": 100, "period_seconds": 604800},
                "B": {"recorded_seconds": 604800, "period_seconds": 604800}}
    values, reasons = ae._metric_table(_svc({"A": 10, "B": 20}, {"A": 100, "B": 200}, coverage), ["A", "B"], w,
                                       ("rejection_rate",))
    assert "rejection_rate" not in values["A"] and "does not cover the whole period" in reasons["A"]
    assert values["B"]["rejection_rate"] == 10.0


def test_rate_wording_switches_the_ranking_metric():
    from llm.assistant import _REJECTION_RATE_WORDING
    assert _REJECTION_RATE_WORDING.search("Which machine has higher rejection rate")
    assert _REJECTION_RATE_WORDING.search("highest percentage of rejected parts")
    assert _REJECTION_RATE_WORDING.search("rate of rejection by machine")
    assert not _REJECTION_RATE_WORDING.search("Which machine has the most rejections")
    assert ab.fmt_value("rejection_rate", 16.78) == "16.78%"


def test_like_for_like_ranking_shows_one_set_of_figures():
    def row(mid, v):
        return {"machine_id": mid, "machine_name": mid, "metric": "rejection", "value": v}
    data = {"metric": "rejection", "order": "desc", "start_date": "2023-01-12", "end_date": "2026-11-16",
            "ranking": [row("VTL-3", 14716), row("HMC-2", 14276), row("VC-37", 14545)],
            "coverage": {"scenario": "C"},
            "common_period": {"available": True, "comparable": True, "basis": "common_window",
                              "start": "2026-06-25 00:00", "end": "2026-11-16 08:50",
                              "ranking": [row("VTL-3", 14716), row("VC-37", 14545), row("HMC-2", 14273)],
                              "top": row("VTL-3", 14716)}}
    main, details = ab.split_details(ab.ranking_answer(data, "which machine has more rejections", str))
    assert "14,273" in main and "14,276" not in main and "On the recorded values alone" not in main
    assert "Totals over each machine's own records" in details and "14,276" in details


# ---- follow-ups keep the previous answer's machines and period, whichever rule picked the analysis ----
from llm import conversation_context as cc

_CMP = {"function_name": "compare_machine_analytics",
        "arguments": {"machine_ids": ["M1", "M2"], "start_date": "2026-11-10", "end_date": "2026-11-16"},
        "raw_data": {"data": [{}]}}
_ONE = {"function_name": "calculate_oee", "arguments": {"machine_id": "M1", "start_date": "2026-11-15",
                                                        "end_date": "2026-11-15"}, "raw_data": {"data": {}}}


def _history(result):
    return [{"role": "user", "content": "x"}, {"role": "assistant", "content": "x", "result": result}]


def _rank(machine_ids=None, **extra):
    return {"intent": "manufacturing", "function": "rank_machines_by_metric",
            "arguments": {"metric": "utilization", "order": "asc", "machine_ids": machine_ids, **extra}}


def test_among_them_ranks_only_the_previous_machines_over_their_period():
    out = cc.contextual_scope(_rank(), "among them which machine has lowest utilization", _history(_CMP), False, False)
    assert out["arguments"]["machine_ids"] == ["M1", "M2"]
    assert (out["arguments"]["start_date"], out["arguments"]["end_date"]) == ("2026-11-10", "2026-11-16")


def test_a_period_in_the_follow_up_replaces_the_previous_period():
    sel = _rank(start_date="2026-10-01", end_date="2026-10-31")
    out = cc.contextual_scope(sel, "of these which one had the lowest utilization last month", _history(_CMP), True,
                              False)
    assert out["arguments"]["machine_ids"] == ["M1", "M2"] and out["arguments"]["start_date"] == "2026-10-01"


@pytest.mark.parametrize("query,mentions", [
    ("which machine has lowest utilization", False),          # no back-reference: a new plant-wide question
    ("among them which has lowest utilization, and VC-9", True),   # names a machine: its own scope
])
def test_new_questions_keep_their_own_scope(query, mentions):
    sel = _rank()
    assert cc.contextual_scope(sel, query, _history(_CMP), False, mentions) is sel


def test_scope_follows_the_parameter_the_function_declares():
    one_machine_fn = {"intent": "manufacturing", "function": "calculate_oee", "arguments": {}}
    out = cc.contextual_scope(one_machine_fn, "what is its OEE", _history(_ONE), False, False)
    assert out["arguments"] == {"machine_id": "M1", "start_date": "2026-11-15", "end_date": "2026-11-15"}
    # two previous machines cannot be squeezed into a one-machine function: left to the usual machine choice
    assert cc.contextual_scope(one_machine_fn, "what is their OEE", _history(_CMP), False, False) is one_machine_fn


@pytest.mark.parametrize("query", ["among both which has more rejections", "of the two which is better",
                                   "both of them, which has the higher OEE", "among them which is lowest"])
def test_back_references_to_two_machines_are_recognised(query):
    from llm.function_selector import _has_contextual_reference
    assert _has_contextual_reference(query)


def test_router_reply_allowance_leaves_room_for_reasoning():
    from llm.router import _ROUTER_OPTIONS
    assert _ROUTER_OPTIONS["num_predict"] >= 600


# ---- combined (several-measure) PDF: each measure's chart with its data below, headings never left alone ----
def test_combined_pdf_prints_each_measures_chart_above_its_table():
    from dashboard import reports
    calls = [{"function": "get_machine_downtime", "arguments": {"machine_id": "M1"}, "result": {"data": {"x": 1}}},
             {"function": "get_machine_production_summary", "arguments": {"machine_id": "M1"},
              "result": {"data": {"y": 2}}}]
    order = []
    import pandas as pd
    with patch.object(reports, "_export_chart_to_temp_png", side_effect=lambda f, r: order.append(("chart", f)) or None), \
            patch.object(reports, "build_detail_table",
                         side_effect=lambda f, r: order.append(("table", f)) or pd.DataFrame({"a": [1]})):
        pdf = reports.generate_pdf_report({"function_name": "multi_analytics_call", "raw_data": {"calls": calls},
                                           "arguments": {"machine_id": "M1"}, "summary": "NOVA\u201102 on 2026\u201111\u201109",
                                           "recommendations": []})
    assert pdf.startswith(b"%PDF")
    # one chart per measure, each requested with that measure's own result
    assert [f for kind, f in order if kind == "chart"] == ["get_machine_downtime", "get_machine_production_summary"]


def test_report_text_uses_characters_the_pdf_font_can_print():
    from dashboard.reports import report_text
    assert report_text("NOVA\u201102 on 2026\u201111\u201109\u00a0(x)") == "NOVA-02 on 2026-11-09 (x)"


# ---- shift-wise follow-up after a combined answer; the user reaches every analysis; filtered status tiles ----
def test_every_analysis_receives_the_signed_in_user():
    from llm import assistant
    seen = {}

    def fake_tool(function_name, arguments, user_id=None):
        seen[function_name] = user_id
        return {"status": "error", "message": "stop"}
    with patch.object(assistant, "execute_tool", side_effect=fake_tool):
        assistant._execute_and_respond("get_shift_analytics", {"machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-14",
                                                               "end_date": "2026-11-14", "metric": "production"},
                                       "shift-wise", pre_validated=True, user_id="u-1")
    assert seen == {"get_shift_analytics": "u-1"}


def test_shift_wise_after_a_combined_answer_covers_every_measure():
    prev = {"function_name": "multi_analytics_call",
            "arguments": {"machine_id": "M1", "start_date": "2026-11-14", "end_date": "2026-11-14"},
            "raw_data": {"calls": [{"function": "get_machine_production_summary", "arguments": {}},
                                   {"function": "get_machine_downtime", "arguments": {}}]}}
    sel = cc.shift_split_followup("Show the same result shift-wise", _history(prev), False)
    assert sel["function"] == "get_shift_analytics" and sel["arguments"]["metric"] == "production"
    assert sel["arguments"]["_also_functions"] == [{"function": "get_shift_analytics",
                                                    "arguments": {"metric": "downtime"}}]
    # a follow-up to that shift-wise answer keeps both metrics
    shift_answer = {"function_name": "multi_analytics_call",
                    "arguments": {"machine_id": "M1", "start_date": "2026-11-14", "end_date": "2026-11-14"},
                    "raw_data": {"calls": [{"function": "get_shift_analytics", "arguments": {"metric": "production"}},
                                           {"function": "get_shift_analytics", "arguments": {"metric": "downtime"}}]}}
    day = cc.relative_period_followup("and the day before?", _history(shift_answer), False)
    assert day["arguments"]["metric"] == "production" and day["arguments"]["start_date"] == "2026-11-13"
    assert day["arguments"]["_also_functions"] == [{"function": "get_shift_analytics",
                                                    "arguments": {"metric": "downtime"}}]


def test_measure_list_runs_entries_that_differ_by_an_argument():
    from llm import assistant
    calls = []

    def fake(function_name, arguments, *a, **k):
        if "_also_functions" in arguments:
            return assistant._execute_measure_list(function_name, arguments, "shift-wise", None, False, None)
        calls.append((function_name, arguments.get("metric")))
        return {"reply": f"{arguments.get('metric')} by shift", "function_name": function_name,
                "arguments": arguments, "raw_data": {"data": {"x": 1}}}
    with patch.object(assistant, "_execute_and_respond", side_effect=fake):
        out = assistant._execute_measure_list(
            "get_shift_analytics", {"machine_id": "M1", "start_date": "2026-11-14", "end_date": "2026-11-14",
                                    "metric": "production", "_also_functions": [
                                        {"function": "get_shift_analytics", "arguments": {"metric": "downtime"}}]},
            "Show the same result shift-wise", None, False, None)
    assert calls == [("get_shift_analytics", "production"), ("get_shift_analytics", "downtime")]
    assert out["reply"].startswith("**Production**") and "**Downtime**" in out["reply"]


def test_filtered_status_tiles_show_matching_out_of_checked_and_only_asked_states():
    from dashboard.charts import build_kpis
    rows = [{"status": "SUCCESS", "state": "OFFLINE"}, {"status": "SUCCESS", "state": "OFFLINE"}]
    tiles = build_kpis("get_current_machine_status", {"data": rows, "filter": "states",
                                                      "states": ["OFFLINE", "ALARM"], "checked_count": 37})
    assert [(label, value) for label, value, _ in tiles] == [("Matching", "2 of 37"), ("Offline", "2"),
                                                              ("In alarm", "0")]


# ---- shift-wise after a ranking; machine names in the "one at a time?" question ----
def _ranking(ids, scope, metric="downtime"):
    return {"function_name": "rank_machines_by_metric",
            "arguments": {"metric": metric, "machine_ids": ids, "start_date": "2026-11-15", "end_date": "2026-11-15"},
            "raw_data": {"data": {"scope": scope, "scope_machine_ids": ids if scope == "subset" else []}}}


def test_shift_wise_after_a_plant_ranking_is_the_plant_shift_breakdown_of_that_measure():
    sel = cc.shift_split_followup("show me the same results shiftwise", _history(_ranking(["M1", "M2", "M3"], "plant")),
                                  False)
    assert sel["function"] == "get_shift_analytics"
    assert sel["arguments"] == {"start_date": "2026-11-15", "end_date": "2026-11-15", "metric": "downtime",
                                "scope": "plant"}


def test_shift_wise_after_a_ranking_of_named_machines_covers_each_machine():
    sel = cc.shift_split_followup("show me the same results shiftwise", _history(_ranking(["M1", "M2"], "subset")),
                                  False)
    assert sel["arguments"]["machine_id"] == "M1" and sel["arguments"]["metric"] == "downtime"
    assert sel["arguments"]["_also_functions"] == [{"function": "get_shift_analytics",
                                                    "arguments": {"machine_id": "M2", "metric": "downtime"}}]


def test_named_machines_that_are_every_allowed_machine_become_the_plant():
    from llm import assistant
    sel = cc.shift_split_followup("shift-wise", _history(_ranking(["M1", "M2"], "subset")), False)
    with patch("backend.authorization.get_authorized_machine_ids", return_value=["M1", "M2"]):
        out = assistant._plant_when_every_machine(sel, "u-1")
    assert out["arguments"] == {"start_date": "2026-11-15", "end_date": "2026-11-15", "metric": "downtime",
                                "scope": "plant"}
    with patch("backend.authorization.get_authorized_machine_ids", return_value=["M1", "M2", "M3"]):
        assert assistant._plant_when_every_machine(sel, "u-1") is sel


def test_a_measure_without_a_shift_breakdown_is_said_plainly():
    from llm import assistant
    sel = cc.shift_split_followup("shift-wise", _history(_ranking(["M1"], "plant", metric="alarms")), False)
    assert sel["deterministic"] == "shift_unsupported"
    reply = assistant._deterministic_selection_reply(sel)["reply"]
    assert reply.startswith("Alarm count is not calculated per shift.") and "downtime" in reply


def test_machine_choice_question_uses_names_and_counts_long_lists():
    from llm import assistant
    with patch.object(assistant, "_machine_name_only", side_effect=lambda m: {"M1": "HMC-2", "M2": "NOVA-02"}.get(m, m)):
        two = assistant._needs_machine_choice_response("calculate_oee", ["M1", "M2"], {})["reply"]
        many = assistant._needs_machine_choice_response("calculate_oee", [f"M{i}" for i in range(1, 38)], {})["reply"]
    assert "HMC-2 and NOVA-02" in two and "M1" not in two
    assert many.startswith("You mentioned 37 machines.") and "_FACTORY" not in many


# ---- shift-wise questions with several measures and/or machines ----
from llm import multi_measure as _mm


@pytest.mark.parametrize("query,measures", [
    ("downtime and OEE of hmc-2 and vtl-4 yesterday shiftwise", ["downtime", "oee"]),
    ("downtime of hmc-2 and vtl-4 yesterday shift-wise", ["downtime"]),
    ("downtime and alarms of hmc-2 yesterday by shift", ["downtime", "alarms"]),
    ("show me the same results shiftwise", []),                 # a follow-up: the follow-up rules handle it
    ("which shift had the most downtime", []),                  # a ranking of shifts: its own handling
    ("What is the production and downtime of hmc-2 last week", []),   # not shift-wise
])
def test_shift_wise_measures_are_recognised(query, measures):
    assert _mm.shift_measures(query) == measures


def _shift_plan(measures, machines=(), plant=False):
    return {"kind": "shift", "measures": list(measures), "machines": list(machines), "plant": plant}


def _run_plan(plan, captured):
    from llm import assistant

    def fake_fresh(user_query, chat_history, date_shortcut, db_range, on_token=None, user_id=None,
                   selection_override=None):
        captured.append(selection_override)
        return {"reply": "answer", "function_name": "multi_analytics_call", "arguments": {}}
    with patch.object(assistant, "_handle_fresh_query", side_effect=fake_fresh):
        return assistant._answer_shift_plan(plan, "q", [], None, {}, "u-1")


def test_every_machine_and_measure_gets_a_shift_breakdown():
    captured = []
    _run_plan(_shift_plan(["downtime", "oee"], ["M1", "M2"]), captured)
    sel = captured[0]
    assert sel["function"] == "get_shift_analytics"
    assert {k: v for k, v in sel["arguments"].items() if k != "_also_functions"} == {"machine_id": "M1",
                                                                                     "metric": "downtime"}
    assert [(e["arguments"].get("machine_id"), e["arguments"]["metric"]) for e in sel["arguments"]["_also_functions"]] \
        == [("M2", "downtime"), ("M1", "oee"), ("M2", "oee")]


def test_a_measure_without_a_shift_breakdown_is_shown_for_the_period_with_a_note():
    captured = []
    _run_plan(_shift_plan(["downtime", "alarms"], ["M1"]), captured)
    alarm = captured[0]["arguments"]["_also_functions"][0]
    assert alarm == {"function": "get_machine_alarm_history", "not_per_shift": "alarms",
                     "arguments": {"machine_id": "M1"}}
    from llm.assistant import _not_per_shift_note
    assert _not_per_shift_note("alarms", {"start_date": "2026-11-15", "end_date": "2026-11-15"}) == \
        "Alarms cannot be shown shift-wise, so this is the total for the whole period (2026-11-15)."


def test_too_many_breakdowns_ask_to_narrow_down():
    out = _run_plan(_shift_plan(["downtime", "oee", "production"], ["M1", "M2", "M3"]), [])
    assert out["reply"].startswith("That is 9 shift breakdowns")


def test_shift_sections_are_labelled_by_measure_and_machine():
    from dashboard.reports import _multi_call_label
    from dashboard.ui import analysis_label
    with patch("dashboard.reports._machine_label", return_value="HMC-2"):
        assert _multi_call_label("get_shift_analytics", {"machine_id": "M1", "metric": "downtime"}) \
            == "Shift-wise Downtime — HMC-2"
    assert analysis_label("get_shift_analytics", {"scope": "plant", "metric": "oee"}) == "Shift-wise OEE — All Machines"


def test_follow_up_to_a_per_machine_shift_answer_keeps_every_part():
    answer = {"function_name": "multi_analytics_call",
              "arguments": {"machine_id": "M1", "start_date": "2026-11-15", "end_date": "2026-11-15"},
              "raw_data": {"calls": [
                  {"function": "get_shift_analytics", "arguments": {"machine_id": "M1", "metric": "downtime"}},
                  {"function": "get_shift_analytics", "arguments": {"machine_id": "M2", "metric": "downtime"}},
                  {"function": "get_shift_analytics", "arguments": {"machine_id": "M1", "metric": "oee"}}]}}
    day = cc.relative_period_followup("and the day before?", _history(answer), False)
    assert day["arguments"]["start_date"] == "2026-11-14" and day["arguments"]["metric"] == "downtime"
    assert day["arguments"]["_also_functions"] == [
        {"function": "get_shift_analytics", "arguments": {"machine_id": "M2", "metric": "downtime"}},
        {"function": "get_shift_analytics", "arguments": {"metric": "oee"}}]


# ---- clean PDF / Excel exports ----
def _erp_like_table(rows=150):
    import pandas as pd
    return pd.DataFrame([{
        "Production Order": f"82005{i:04d}", "Operation": "Machining", "FactoryDB Status": "Completed",
        "Recorded Produced Quantity": 5.0, "Recorded Rejected Quantity": float(i % 2),
        "Execution Start": "2026-11-05T12:11:43.903285", "Machine ID": "_FACTORY00001D01M08",
        "output_id": i, "status_code": 2, "planned_setup_raw": "0", "exported": False, "closed": True,
        "issues": [], "work_centre_name": None, "machine_display_name": "VC-37", "completion_ratio": 1.25,
        "Material": f"SN{i}", "Material Description": "Valve", "Operation Sequence": 10, "Planned Date": "2026-11-05",
        "Task ID": i, "ERP Input Row": i + 1,
    } for i in range(rows)])


def test_export_tables_drop_internal_fields_and_read_cleanly():
    from dashboard.export_tables import clean_export_table
    with patch("dashboard.export_tables._machine_name", side_effect=lambda v: "VC-37"):
        excel, _ = clean_export_table(_erp_like_table(3), "excel")
    cols = list(excel.columns)
    for internal in ("output_id", "status_code", "planned_setup_raw", "exported", "closed", "issues",
                     "work_centre_name", "machine_display_name"):
        assert internal not in cols and internal.replace("_", " ").title() not in cols
    assert "Completion Ratio" in cols and "Machine" in cols and "Machine ID" not in cols
    row = excel.iloc[0]
    assert row["Execution Start"] == "2026-11-05 12:11" and row["Machine"] == "VC-37"
    assert row["Recorded Produced Quantity"] == 5 and row["Completion Ratio"] == 1.25


def test_pdf_tables_fit_the_page_and_say_what_is_in_excel():
    from dashboard.export_tables import PDF_MAX_COLUMNS, PDF_MAX_ROWS, clean_export_table
    with patch("dashboard.export_tables._machine_name", side_effect=lambda v: "VC-37"):
        pdf, notes = clean_export_table(_erp_like_table(150), "pdf")
    assert len(pdf) == PDF_MAX_ROWS and len(pdf.columns) <= PDF_MAX_COLUMNS
    assert "Machine" not in pdf.columns                     # the same in every row: stated once in the note
    assert notes[0] == "Showing the first 100 of 150 rows; the Excel export has all of them."
    assert any(n.startswith("Same for every row: ") and "Machine VC-37" in n for n in notes)
    assert list(pdf.columns)[0] == "Production Order"
    assert any("Operation Machining" in n and "FactoryDB Status Completed" in n for n in notes)


def test_every_analysis_has_a_readable_report_name_and_file_name():
    from dashboard.reports import _FILE_LABEL, _analysis_name, report_file_name
    from llm.function_schemas import FUNCTION_SCHEMAS
    for schema in FUNCTION_SCHEMAS:
        name = _analysis_name(schema["name"])
        assert "_" not in name and not name.startswith("get"), name
        assert schema["name"] in _FILE_LABEL, schema["name"]
    with patch("dashboard.reports._machine_label", return_value="VC-37"):
        assert report_file_name({"function_name": "get_production_order_progress", "arguments": {
            "machine_ids": ["M8"], "start_date": "2026-01-01", "end_date": "2026-11-16"}}, "pdf") == \
            "Production-Orders_VC-37_2026-01-01_to_2026-11-16.pdf"


def test_request_line_names_the_machine_and_the_period():
    from dashboard.reports import describe_analysis_request
    with patch("dashboard.reports._machine_label", return_value="VC-37"):
        assert describe_analysis_request("get_production_order_progress", {
            "machine_ids": ["M8"], "start_date": "2026-01-01", "end_date": "2026-11-16"}) == \
            "Production Orders & Tasks for VC-37 from 01-Jan-2026 to 16-Nov-2026."
    assert describe_analysis_request("get_oee_analytics", {"start_date": "2026-11-15", "end_date": "2026-11-15"}) == \
        "OEE Analysis for the whole plant on 15-Nov-2026."


# ---- ERP task questions: status from the question, honest counts, short plan-vs-actual answer ----
@pytest.mark.parametrize("query,status", [
    ("show me erp orders where the tasks are aborted plantwide", 3),
    ("erp tasks on hold for VC-37", 4),
    ("which erp tasks have not started", 0),
    ("What is the erp tasks assigned plantwide", None),
    ("erp tasks completed or aborted", None),                  # two statuses: no single filter
])
def test_task_status_comes_from_factory_data_status_names(query, status):
    from llm.function_selector import task_status_in
    assert task_status_in(query) == status


def test_erp_selection_passes_the_asked_status():
    from llm.function_selector import _erp_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]):
        sel = _erp_selection("show me erp orders where the tasks are aborted plantwide")
    assert sel["function"] == "get_production_order_progress" and sel["arguments"]["status"] == 3


def _task(i, status="Completed", planned=10, produced=10):
    return {"order": f"O{i}", "operation_sequence": 10, "machine_id": "M1", "machine_name": "TC-31",
            "status": status, "planned_quantity": planned, "produced_quantity": produced}


def test_a_cut_off_list_is_the_latest_n_and_a_status_names_the_tasks():
    data = {"tasks": [_task(i, "Aborted") for i in range(50)], "truncated": True, "filters": {"status": 3}}
    text = ab.erp_tasks_answer(data, {}, "erp orders where the tasks are aborted", str)
    assert text.startswith("**The latest 50 aborted production task(s) on TC-31**")
    assert "50 aborted" in text and ": 50 aborted." not in text


def test_assigned_is_explained_not_ignored():
    data = {"tasks": [_task(1)], "filters": {}}
    assert "Every task listed is assigned to a machine" in ab.erp_tasks_answer(data, {}, "erp tasks assigned", str)


def test_plan_versus_actual_answer_is_short_with_a_list():
    tasks = [_task(1, planned=1, produced=18), _task(2, planned=17, produced=0), _task(3, planned=10, produced=10)]
    data = {"tasks": tasks, "filters": {"start_date": "2026-06-25", "end_date": "2026-11-11"}}
    main, details = ab.split_details(ab.erp_tasks_answer(
        data, {}, "Which ERP orders on TC-31 have the biggest plan-versus-actual difference", str))
    assert main.startswith("**TC-31, 2026-06-25 to 2026-11-11:** 3 task(s); produced **28** against **28** planned "
                           "(**100.0%**). 1 task(s) fell short, by 17 parts in total.")
    assert "Biggest differences:\n- Order O1, operation 10: planned 1, produced 18 (+17)" in main
    assert "- Order O2, operation 10: planned 17, produced 0 (−17)" in main
    assert "not added up per order" in details and "not added up per order" not in main


def test_a_dropped_header_row_does_not_make_a_cut_off_task_list_look_complete():
    from types import SimpleNamespace as NS
    from factory_data.orders import get_order_progress
    header = {"sapproductionorder": "Production Order", "sapproductionorderquatity": "Production Order Quatity"}
    rows = [header] + [{"sapproductionorder": f"O{i}", "picode": i, "status": 2} for i in range(3)]   # limit 3, 4 back
    repo = NS(order_rows=lambda filters: rows[:filters["limit"]], order_missing_columns=lambda: [])
    result = get_order_progress(repo, limit=3)
    assert result.data["truncated"] is True and len(result.data["tasks"]) == 3


# ---- machine names that do not exist; several machines answered side by side ----
def _resolver_with(names):
    from llm.machine_resolver import MachineResolver
    r = MachineResolver()
    machines = [{"machine_id": f"_D{i:02d}", "machine_name": n} for i, n in enumerate(names, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


_NAMES = ["HMC -2", "NOVA-02(SR-32)", "CY-52", "VC-9", "VC-37", "VTL-4", "H-TURN65", "TC-31"]


@pytest.mark.parametrize("query,unknown", [
    ("What is the oee of hmc-2 and cy-9 for last week", [("cy-9", "CY-52")]),
    ("downtime reason for vc-39 yesterday", [("vc-39", "VC-37")]),
    ("oee of hmc2 and NOVA 02 last week", []),                  # spelling style does not matter
    ("nova-02 and sr-32", []),                                  # both designations of NOVA-02(SR-32)
    ("shift 2 downtime of tc-31 top 3", []),                    # not written like a machine name
    ("vtl-4 and h-turn65", []),
])
def test_unknown_machine_names_are_found_and_never_swapped(query, unknown):
    assert _resolver_with(_NAMES).unknown_names(query) == unknown


def test_unknown_machine_is_reported_and_the_rest_is_answered():
    from llm import assistant
    resolver = _resolver_with(_NAMES)
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "extract_machine_mentions", side_effect=lambda q, **k: ["_D01"] if "hmc" in q else []):
        note, asked = assistant._unknown_machine_note("What is the oee of hmc-2 and cy-9 for last week")
        assert note == "There is no machine called CY-9 in FactoryDB, so it is not included. The closest configured name is CY-52."
        assert asked == "What is the oee of hmc-2 for last week"
        note, asked = assistant._unknown_machine_note("oee of cy-9 last week")
        assert asked is None and note.startswith("There is no machine called CY-9 in FactoryDB. The closest")


def test_several_machines_with_comparable_measures_are_one_comparison():
    from llm import assistant
    captured = []

    def fake_fresh(user_query, chat_history, date_shortcut, db_range, on_token=None, user_id=None,
                   selection_override=None):
        captured.append(selection_override)
        return {"reply": "answer", "function_name": "compare_machine_analytics", "arguments": {}}
    with patch.object(assistant, "_handle_fresh_query", side_effect=fake_fresh):
        assistant._answer_machines_plan({"kind": "machines", "measures": ["oee", "downtime"], "machines": ["M1", "M2"]},
                                        "OEE and downtime of HMC-2 and VTL-4 last week", [], None, {}, "u-1")
        assistant._answer_machines_plan({"kind": "machines", "measures": ["downtime"], "machines": ["M1", "M2"]},
                                        "downtime reasons for HMC-2 and VTL-4 last week", [], None, {}, "u-1")
    compare, reasons = captured
    assert compare["function"] == "compare_machine_analytics" and compare["arguments"] == {"machine_ids": ["M1", "M2"]}
    assert reasons["function"] == "get_machine_downtime" and reasons["arguments"]["machine_id"] == "M1"
    assert reasons["arguments"]["_also_functions"] == [{"function": "get_machine_downtime",
                                                        "arguments": {"machine_id": "M2"}}]


def test_several_machines_are_recognised_for_one_or_more_measures():
    from llm import assistant
    with patch.object(assistant, "extract_machine_mentions", return_value=["M1", "M2"]):
        assert assistant._measure_list_plan("what is the oee of hmc-2 and vtl-4 last week") == \
            {"kind": "machines", "measures": ["oee"], "machines": ["M1", "M2"]}
        assert assistant._measure_list_plan("OEE and downtime of HMC-2 and VTL-4 last week")["measures"] == \
            ["oee", "downtime"]
        assert assistant._measure_list_plan("compare hmc-2 and vtl-4 last week") is None    # its own comparison path


# ---- plant-wide alarm history and setup time; scope question first ----
def test_alarm_and_setup_have_the_machine_wise_plant_wide_choice():
    from constants import SCOPE_ANALYSIS_TYPES, scope_options
    assert SCOPE_ANALYSIS_TYPES["alarm"]["plant_function"] == "get_alarm_analytics"
    assert SCOPE_ANALYSIS_TYPES["setup"]["plant_function"] == "get_plant_setup_time"
    assert scope_options("alarm") == ("Machine-wise Alarm History", "Plant-wide Alarm History")
    from dashboard.ui import SINGLE_MACHINE_FUNCTIONS
    assert {"get_machine_alarm_history", "get_machine_setup_time"} <= SINGLE_MACHINE_FUNCTIONS


def test_plant_alarm_answer_names_totals_machines_and_codes():
    data = {"start_date": "2026-11-15", "end_date": "2026-11-15", "machines_checked": 37, "total_alarm_count": 1656,
            "machines": [{"machine_id": "M1", "machine_name": "VTL-4", "alarm_count": 907, "top_code": "4503",
                          "top_code_description": "Door open", "top_code_count": 50},
                         {"machine_id": "M2", "machine_name": "HMC-2", "alarm_count": 749, "top_code": "81"}],
            "by_code": [{"alarm_code": "4503", "description": "Door open", "count": 90, "machines": 2}],
            "machines_without_alarm_records": ["M3"], "machines_not_read": []}
    main, details = ab.split_details(ab.plant_alarm_answer(data, "yesterday's alarm history plantwide", str))
    assert main.startswith("**1,656 alarm records** across **2 machine(s)** on 2026-11-15 (of 37 checked).")
    assert "- VTL-4: 907 (most often code 4503, Door open)" in main
    assert "- Code 4503 (Door open): 90 records on 2 machine(s)" in main
    assert "1 machine(s) have no alarm records" in details


def test_plant_alarm_summary_counts_per_machine_and_per_code():
    from types import SimpleNamespace as NS
    from backend import function_registry as fr
    from factory_data.results import Result, Status
    per = {"M1": {"status": "SUCCESS", "reason_code": None, "data": {"machine_name": "VTL-4", "alarm_count": 5,
                  "by_code": [{"alarm_code": "1", "description": "A", "count": 3}, {"alarm_code": "2", "count": 2}]}},
           "M2": {"status": "SUCCESS", "reason_code": None, "data": {"machine_name": "HMC-2", "alarm_count": 4,
                  "by_code": [{"alarm_code": "1", "description": "A", "count": 4}]}},
           "M3": {"status": "NO_DATA", "reason_code": "NO_ROWS", "data": None}}
    service = NS(repo=NS(), alarm_history=lambda ids, w: Result(Status.SUCCESS, {"machines": per}))
    with patch.object(fr, "_authorized_ids", return_value=["M1", "M2", "M3"]), \
            patch.object(fr, "get_service", return_value=service), \
            patch.object(fr, "_period", return_value=NS(start=None, end=None)), \
            patch.object(fr, "_prefetch_scope"):
        out = fr.get_alarm_analytics("2026-11-15", "2026-11-15", user_id="u-1")
    data = out["data"]
    assert data["total_alarm_count"] == 9 and data["machines_with_alarms"] == 2
    assert [m["machine_name"] for m in data["machines"]] == ["VTL-4", "HMC-2"]
    assert data["by_code"][0] == {"alarm_code": "1", "description": "A", "count": 7, "machines": 2}
    assert data["machines_without_alarm_records"] == ["M3"]


@pytest.mark.parametrize("query,measures", [
    ("give me rejection analysis and oee analysis of vc19", ["rejection", "oee"]),
    ("oee report and downtime breakdown of vc19", ["oee", "downtime"]),
    ("rejection analysis, downtime analysis and oee analysis for hmc-2", ["rejection", "downtime", "oee"]),
    ("oee analysis of vc19", []),                              # one measure: its usual path
])
def test_words_like_analysis_between_measures_still_make_a_list(query, measures):
    assert _mm.measures_in(query) == measures
