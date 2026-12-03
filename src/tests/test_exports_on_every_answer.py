"""Review 20 Nov 2026: "Which machines are in alarm or offline" with one match had no table and no export, an OEE for
a period still running (14-20 Nov) had no export, "which machine has highest downtime and oee" lost the OEE ranking,
and an undated ranking ran over the whole history (99 s)."""
import io
from unittest.mock import patch

import pytest

from dashboard import charts, reports, ui

ROW = {"machine_id": "M12", "machine_name": "VTL-4", "status": "SUCCESS", "state": "ALARM", "alarm_code": "81",
       "status_duration_seconds": 30, "program": "6338", "age_seconds": 16}


# --- 1. table and export on every answer with data -----------------------------------------------------------
def test_a_fleet_status_question_with_one_match_keeps_its_table_and_count_cards():
    raw = {"status": "success", "data": [ROW], "filter": "states", "states": ["ALARM", "OFFLINE"], "checked_count": 37}
    assert charts.build_detail_table("get_current_machine_status", raw) is not None
    labels = [k[0] for k in charts.build_kpis("get_current_machine_status", raw)]
    assert "State" not in labels and any("Matching" in label for label in labels)


def test_a_question_about_one_machine_keeps_its_state_cards():
    raw = {"status": "success", "data": [ROW], "checked_count": 1}
    assert charts.build_detail_table("get_current_machine_status", raw) is None
    assert [k[0] for k in charts.build_kpis("get_current_machine_status", raw)][0] == "State"


def test_the_export_is_offered_even_when_no_chart_or_table_is_drawn():
    response = {"function_name": "get_current_machine_status", "reply": "VTL-4 is in alarm.", "summary": "x",
                "raw_data": {"status": "success", "data": [ROW], "checked_count": 1}, "arguments": {}}
    shown = []
    with patch.object(ui, "_render_export_button", side_effect=lambda r, k: shown.append(k)), \
            patch.object(ui, "render_kpis"), patch.object(ui, "_results_available", return_value=False):
        ui.render_analysis_result(response, msg_key=7)
    assert shown == [7]


# --- 2. results that only carry a coverage note are exported with the note -------------------------------------
IN_PROGRESS = {"status": "error", "state": "PARTIAL", "reason_code": "PERIOD_IN_PROGRESS",
               "message": "The period has not ended; these values cover 2026-11-14 to 2026-11-20 11:52.",
               "data": {"oee": 42.92, "availability": 73.67, "performance": 67.2, "quality": 86.65}}


def _oee(raw):
    return {"function_name": "calculate_oee", "summary": "The OEE for VC-19 is 42.92%.", "reply": "x",
            "raw_data": raw, "arguments": {"machine_id": "M38", "start_date": "2026-11-14", "end_date": "2026-11-20"}}


@pytest.mark.parametrize("reason", sorted(reports.COVERAGE_NOTE_REASONS))
def test_a_coverage_note_does_not_block_the_export(reason):
    assert ui._export_available(_oee(dict(IN_PROGRESS, reason_code=reason)))


@pytest.mark.parametrize("raw", [
    {"status": "error", "state": "PARTIAL", "reason_code": "MACHINE_RESULTS_MIXED", "data": {"oee": 1}},
    {"status": "error", "state": "PARTIAL", "reason_code": "PERIOD_IN_PROGRESS", "data": None},
    {"status": "no_data", "state": "NO_DATA"},
    {"status": "error", "state": "UNAUTHORIZED"},
    {"status": "error", "state": "UNAVAILABLE"},
    {"status": "error", "state": "INVALID_INPUT"},
])
def test_real_gaps_and_failures_are_still_never_exported(raw):
    assert not ui._export_available(_oee(raw))


def test_the_report_opens_with_the_coverage_note():
    from openpyxl import load_workbook
    response = _oee(IN_PROGRESS)
    assert reports.coverage_notes(response) == [IN_PROGRESS["message"]]
    wb = load_workbook(io.BytesIO(reports.generate_excel_report(response)))
    text = " ".join(str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value)
    assert "Note: The period has not ended" in text
    assert reports.generate_pdf_report(response)[:4] == b"%PDF"


def test_a_combined_answer_with_a_part_still_running_is_exported():
    response = {"function_name": "multi_analytics_call", "summary": "x", "reply": "x", "arguments": {},
                "raw_data": {"calls": [
                    {"function": "calculate_oee", "arguments": {"machine_id": "M38"}, "result": IN_PROGRESS},
                    {"function": "get_machine_downtime", "arguments": {"machine_id": "M01"},
                     "result": {"status": "success", "state": "SUCCESS", "data": {"total_downtime_hours": 1}}}]}}
    assert ui._export_available(response) and reports.coverage_notes(response) == [IN_PROGRESS["message"]]


# --- 4. a ranking without a period asks for one --------------------------------------------------------------
def test_an_undated_ranking_asks_for_the_period():
    from llm.assistant import undated_period_policy
    from llm.request_scope import get_missing_date_params
    assert undated_period_policy("rank_machines_by_metric", "which machine has highest downtime") == "ask"
    assert get_missing_date_params("rank_machines_by_metric", {"metric": "downtime"}) == ["start_date", "end_date"]
    assert get_missing_date_params("rank_machines_by_metric", {"metric": "downtime", "start_date": "2026-11-09",
                                                               "end_date": "2026-11-15"}) == []
