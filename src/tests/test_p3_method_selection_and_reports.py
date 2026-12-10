from types import SimpleNamespace
from unittest.mock import patch

from dashboard.reports import generate_excel_report, generate_pdf_report, report_metadata
from factory_data import production_screen
from llm.function_schemas import FUNCTION_SCHEMAS
from llm.assistant import generate_response
from io import BytesIO
from datetime import datetime, timedelta
from openpyxl import load_workbook
from pypdf import PdfReader
from tests.factory_data_p2.fake_repo import FakeRepo, machine as fake_machine


class _Response:
    status_code = 200

    @staticmethod
    def json():
        return [[
            {"machineid": "_FACTORY00001D01M13", "machinename": "Cell 1", "tpctcount": 0},
            {"ShiftName": "Shift A", "Date": "2026-10-01"},
        ]]


def _schema(name):
    return next(item for item in FUNCTION_SCHEMAS if item["name"] == name)


def test_all_production_tools_default_to_production_screen_without_clarification():
    for name in ("get_production_summary", "get_plant_production_summary", "get_machine_production_summary"):
        schema = _schema(name)
        assert "calculation_method" not in schema["parameters"]["required"]
        method = schema["parameters"]["properties"]["calculation_method"]
        assert method["default"] == "production_screen"
        assert method["enum"] == [
            "reporting", "production_screen"
        ]


def test_production_screen_zero_is_data_and_method_label_is_exact():
    repo = _ProductionScreenRepo([])
    repo.machines = {"_FACTORY00001D01M13": fake_machine("_FACTORY00001D01M13", machine_name="Cell 1")}
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}):
        result = production_screen.calculate(7, ["_FACTORY00001D01M13"], "2026-10-01", "2026-10-01",
                                             service=SimpleNamespace(repo=repo))

    assert result["state"] == "SUCCESS"
    assert result["data"]["total_production"] == 0
    assert result["data"]["calculation_method_label"] == "FactoryDB Production screen"


def test_production_screen_denies_entire_multimachine_scope_before_request():
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}):
        result = production_screen.calculate(7, ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "2026-10-01", "2026-10-01")
    assert result["state"] == "UNAUTHORIZED"


def test_production_screen_empty_rows_are_no_data_not_zero():
    repo = _ProductionScreenRepo([], history_exists=False)
    repo.machines = {"_FACTORY00001D01M13": fake_machine("_FACTORY00001D01M13")}
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}):
        result = production_screen.calculate(7, ["_FACTORY00001D01M13"], "2026-10-01", "2026-10-01",
                                             service=SimpleNamespace(repo=repo))
    assert result["state"] == "NO_DATA"
    assert result["reason_code"] == "NO_MATCHING_RECORDS"
    assert result["data"]["daily_data"][0]["state"] == "NO_DATA"
    assert result["data"]["daily_data"][0]["production"] is None


def test_partcount_screen_uses_strict_increases_and_resets_each_shift():
    payload = [
        [
            {"machineid": "_FACTORY00001D01M13", "tpct": 7, "starttime": "2026-10-01T08:00:00"},
            {"machineid": "_FACTORY00001D01M13", "tpct": 8, "starttime": "2026-10-01T09:00:00"},
            {"ShiftName": "A", "DateFormat": "dd-MM-yyyy", "Date": "2026-10-01"},
        ],
        [
            {"machineid": "_FACTORY00001D01M13", "tpct": 30, "starttime": "2026-10-01T16:00:00"},
            {"machineid": "_FACTORY00001D01M13", "tpct": 31, "starttime": "2026-10-01T17:00:00"},
            {"ShiftName": "B", "DateFormat": "dd-MM-yyyy", "Date": "2026-10-01"},
        ],
    ]
    rows, has_source_rows = production_screen._rows_from_response(payload)
    assert has_source_rows
    assert [row["partcount"] for row in rows] == [1, 1]
    assert [row["shift"] for row in rows] == ["A", "B"]


class _ProductionScreenRepo(FakeRepo):
    def __init__(self, rows, history_exists=True):
        super().__init__()
        self.screen_rows = rows
        self.history_exists = history_exists

    def shift_rows(self):
        return [{"slno": 1, "name": "Shift A",
                 "start": datetime(2000, 1, 1, 8), "end": datetime(2000, 1, 1, 16)}]

    def production_screen_shift_rows(self, _machine, _window, _shift_end, known_views=None,
                                    counter_lookback_start=None):
        self.last_known_views = known_views
        self.last_counter_lookback_start = counter_lookback_start
        return self.screen_rows


def test_production_screen_backend_uses_configured_shift_and_returns_increment_rows():
    rows = [
        {"machine_id": "_FACTORY00001D01M13", "program": "P1", "product_id": "X", "work_order_id": "W1",
         "standard_cycle_time": "1M", "starttime": datetime(2026, 10, 1, 8),
         "endtime": datetime(2026, 10, 1, 9), "duration": timedelta(hours=1),
         "tpct": 12, "tpctcount": 1, "runningtime": 300, "othertime": 60},
        {"machine_id": "_FACTORY00001D01M13", "program": "P1", "product_id": "X", "work_order_id": "W1",
         "standard_cycle_time": "1M", "starttime": datetime(2026, 10, 1, 9),
         "endtime": datetime(2026, 10, 1, 16), "duration": timedelta(hours=7),
         "tpct": 13, "tpctcount": 1, "runningtime": 300, "othertime": 60},
    ]
    repo = _ProductionScreenRepo(rows)
    repo.machines = {"_FACTORY00001D01M13": fake_machine("_FACTORY00001D01M13", machine_name="Cell 1")}
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}):
        result = production_screen.calculate(7, ["_FACTORY00001D01M13"], "2026-10-01", "2026-10-01",
                                             service=SimpleNamespace(repo=repo))
    assert result["state"] == "SUCCESS"
    assert result["data"]["total_production"] == 1
    assert result["data"]["records"][0]["shift"] == "Shift A"
    assert result["data"]["records"][0]["date"] == "2026-10-01"
    assert result["data"]["daily_data"] == [{
        "date": "2026-10-01", "shift_id": 1, "shift": "Shift A",
        "start": "2026-10-01T08:00:00", "end": "2026-10-01T16:00:00",
        "production": 1, "state": "SUCCESS", "in_progress": False, "machine_id": "_FACTORY00001D01M13", "machine_name": "Cell 1",
    }]
    assert result["data"]["shift_totals"][0]["production"] == 1


def test_report_method_label_and_authorized_machine_scope():
    meta = report_metadata("get_production_summary", {
        "start_date": "2026-10-01", "end_date": "2026-10-02",
        "calculation_method": "production_screen", "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M18"],
    })
    assert meta["calculation_method"] == "Production screen"
    assert "VTL-1" in meta["machines"] and "VTL-3" in meta["machines"] and "_FACTORY00001D01M13" not in meta["machines"]


def _production_screen_report_response():
    return {
        "function_name": "get_machine_production_summary",
        "arguments": {
            "machine_id": "_FACTORY00001D01M13", "start_date": "2026-10-01", "end_date": "2026-10-02",
            "calculation_method": "production_screen",
        },
        "raw_data": {
            "status": "success", "state": "SUCCESS",
            "data": {
                "calculation_method": "production_screen",
                "calculation_method_label": "FactoryDB Production screen",
                "machine_id": "_FACTORY00001D01M13", "start_date": "2026-10-01", "end_date": "2026-10-02",
                "total_production": 0,
                "daily_data": [{"date": "2026-10-01", "production": 0, "rows": []},
                               {"date": "2026-10-02", "production": None, "state": "NO_DATA"}],
            },
        },
        "summary": "Production-screen report summary.", "recommendations": [], "error": False,
    }


def test_production_screen_report_tables_keep_zero_and_missing_distinct():
    import pandas as pd
    from dashboard.charts import build_detail_table
    table = build_detail_table("get_machine_production_summary", _production_screen_report_response()["raw_data"])
    assert table["Production"].iloc[0] == 0
    assert pd.isna(table["Production"].iloc[1])
    assert list(table["Data Status"]) == ["SUCCESS", "NO_DATA"]


def test_production_screen_shift_rows_reach_prompt_and_user_data_table():
    from dashboard.charts import build_detail_table
    from llm.assistant import _trim_for_llm_context

    data = {
        "calculation_method": "production_screen", "machine_id": "_FACTORY00001D01M13", "total_production": 5,
        "daily_data": [{"date": "2026-10-01", "shift_id": 1, "shift": "Shift A",
                        "start": "2026-10-01T08:00:00", "end": "2026-10-01T16:00:00",
                        "production": 5, "state": "SUCCESS"}],
        "shift_totals": [{"shift_id": 1, "shift": "Shift A", "production": 5,
                          "covered_days": ["2026-10-01"], "missing_days": []}],
    }
    trimmed = _trim_for_llm_context(data, "get_machine_production_summary")
    assert trimmed["shift_totals"][0]["production"] == 5
    assert trimmed["daily_data"][0]["shift"] == "Shift A"

    response = {"status": "success", "data": data}
    table = build_detail_table("get_machine_production_summary", response)
    assert table.loc[0, "Shift"] == "Shift A"
    assert table.loc[0, "Production"] == 5


def test_shift_production_narrative_uses_period_totals_and_does_not_summarize_one_day():
    from llm.assistant import generate_response

    daily = []
    for day in range(20, 28):
        d = f"2025-05-{day:02d}"
        daily.extend([
            {"date": d, "shift_id": 1, "shift": "Shift A", "production": 1, "state": "SUCCESS"},
            {"date": d, "shift_id": 2, "shift": "Shift B", "production": 2, "state": "SUCCESS"},
            {"date": d, "shift_id": 3, "shift": "Shift C", "production": 3, "state": "SUCCESS"},
        ])
    machine = {
        "machine_id": "M01", "machine_name": "Machine 01", "total_production": 48,
        "daily_data": daily,
        "shift_totals": [
            {"shift_id": 1, "shift": "Shift A", "production": 8, "covered_days": 8, "missing_days": 0},
            {"shift_id": 2, "shift": "Shift B", "production": 16, "covered_days": 8, "missing_days": 0},
            {"shift_id": 3, "shift": "Shift C", "production": 24, "covered_days": 8, "missing_days": 0},
        ],
    }
    data = {"calculation_method": "production_screen", "start_date": "2025-05-20",
            "end_date": "2025-05-27", "machines": [machine]}

    text, recommendations = generate_response(
        "get_machine_production_summary", {}, {"status": "success", "state": "SUCCESS", "data": data},
        "Show the production of machine M01 for each shift from 20-05-2025 to 27-05-2025")

    assert recommendations == []
    assert "2025-05-20 to 2025-05-27" in text
    assert "Total production: 48 units" in text
    assert "Shift A: 8 units" in text and "Shift B: 16 units" in text and "Shift C: 24 units" in text
    assert "Highest-production shift: Shift C (24 units)" in text
    assert "Daily shift details" in text


def test_partial_shift_narrative_withholds_highest_shift_and_names_missing_coverage():
    from llm.assistant import generate_response

    machine = {
        "machine_id": "M01", "total_production": 2,
        "daily_data": [{"date": "2025-05-20", "shift": "Shift A", "state": "SUCCESS"}],
        "shift_totals": [
            {"shift_id": 1, "shift": "Shift A", "production": 2, "covered_days": 1, "missing_days": 0},
            {"shift_id": 2, "shift": "Shift B", "production": 0, "covered_days": 0, "missing_days": 1},
        ],
    }
    data = {"calculation_method": "production_screen", "start_date": "2025-05-20",
            "end_date": "2025-05-20", "machines": [machine]}
    text, _ = generate_response("get_machine_production_summary", {},
        {"status": "partial", "state": "PARTIAL", "data": data},
        "Show production for each shift from 20-05-2025 to 20-05-2025")

    assert "Production recorded in available source data: 2 units" in text
    assert "1 day without source data" in text
    assert "Highest-production shift" not in text


def test_oee_aggregate_reply_does_not_claim_daily_endpoint_values_or_perfect_quality():
    text, recommendations = generate_response(
        "calculate_oee", {"machine_id": "M01", "start_date": "2025-01-01", "end_date": "2025-01-31"},
        {"status": "success", "state": "SUCCESS", "data": {
            "machine_id": "M01", "start_date": "2025-01-01", "end_date": "2025-01-31",
            "oee": 0.0, "availability": 0.0, "performance": 0.0, "quality": 100,
            "production_count": 0}}, "OEE of M01 in January")

    assert recommendations == []
    assert "**OEE for M01** from 2025-01-01 to 2025-01-31" in text
    assert "cover the whole period as one aggregate, not separate daily values" in text
    assert "not evidence of perfect product quality" in text


def test_production_screen_shift_chart_has_one_color_and_legend_entry_per_shift():
    from dashboard.charts import _fig_machine_production

    data = {"calculation_method": "production_screen", "daily_data": [
        {"date": "2025-05-20", "shift": "Shift A", "production": 1, "state": "SUCCESS"},
        {"date": "2025-05-20", "shift": "Shift B", "production": 2, "state": "SUCCESS"},
        {"date": "2025-05-20", "shift": "Shift C", "production": 3, "state": "SUCCESS"},
        {"date": "2025-05-21", "shift": "Shift A", "production": 0, "state": "NO_DATA"},
    ]}
    fig = _fig_machine_production(data)

    assert [trace.name for trace in fig.data] == ["Shift A", "Shift B", "Shift C"]
    assert len({trace.marker.color for trace in fig.data}) == 3


def test_pdf_and_excel_reports_contain_method_period_machine_summary_and_detail_rows():
    response = _production_screen_report_response()
    pdf = generate_pdf_report(response)
    pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)
    assert "Executive Summary" in pdf_text
    assert "Production screen" in pdf_text and "FactoryDB" not in pdf_text
    assert "VTL-1" in pdf_text and "01-Oct-2026 to 02-Oct-2026" in pdf_text

    workbook = load_workbook(BytesIO(generate_excel_report(response)), data_only=True)
    summary_cells = " ".join(str(cell.value) for row in workbook["Summary"].iter_rows() for cell in row
                              if cell.value is not None)
    assert "Executive Summary" in summary_cells
    assert "Production screen" in summary_cells and "FactoryDB" not in summary_cells
    assert "VTL-1" in summary_cells and "01-Oct-2026 to 02-Oct-2026" in summary_cells
    details = workbook["Underlying Data"]
    rows = list(details.iter_rows(values_only=True))
    assert any("SUCCESS" in tuple(map(str, row)) for row in rows)
    assert any("NO_DATA" in tuple(map(str, row)) for row in rows)


def test_incomplete_results_cannot_be_exported_as_complete_reports():
    response = _production_screen_report_response()
    response["raw_data"]["status"] = "error"
    response["raw_data"]["state"] = "PARTIAL"
    import pytest
    with pytest.raises(ValueError, match="Incomplete analytics"):
        generate_pdf_report(response)
    with pytest.raises(ValueError, match="Incomplete analytics"):
        generate_excel_report(response)
