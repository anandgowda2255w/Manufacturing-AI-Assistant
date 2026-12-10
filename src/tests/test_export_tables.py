"""Part-wise / operator-wise OEE and work order answers have a data table (so the Data table tab and the PDF / Excel
exports are offered), and a utilization answer's table carries its utilization values.
Values modelled on HMC -2, 19 June 2026 (FactoryDB PartWise OEE, Options = Shift)."""
from dashboard.charts import build_detail_table
from dashboard.reports import generate_excel_report, generate_pdf_report

ROWS = [{"date": "2026-06-19", "shift": s, "operator_id": "NA", "program": "O7260", "product_id": "937260-2",
         "work_order_id": "31111663", "availability": 100.0, "performance": p, "quality": 100.0, "oee": p,
         "output": o, "rejected": 0} for s, p, o in (("A", 95.16, 4), ("B", 47.74, 2), ("C", 0.0, 0))]
PART = {"state": "SUCCESS", "data": {"by": "part", "granularity": "shift", "machine_id": "_M01", "machine_name": "HMC -2",
                                     "start_date": "2026-06-19", "end_date": "2026-06-19", "rows": ROWS,
                                     "days": [], "average_oee": 47.63}}


def test_part_wise_table_has_the_factory_data_columns():
    df = build_detail_table("get_part_wise_oee", PART)
    assert list(df.columns) == ["Date", "Shift", "Program", "Product (N1)", "Work order (N2)", "Availability (%)",
                                "Performance (%)", "Quality (%)", "OEE (%)", "Output", "Rejected"]
    assert list(df["OEE (%)"]) == [95.16, 47.74, 0.0] and list(df["Output"]) == [4, 2, 0]


def test_operator_wise_table_adds_the_operator_column():
    raw = {"state": "SUCCESS", "data": dict(PART["data"], by="operator")}
    df = build_detail_table("get_operator_wise_oee", raw)
    assert "Operator" in df.columns and len(df) == 3


def test_work_order_table():
    raw = {"state": "SUCCESS", "data": {"granularity": "day", "machine_id": "_M01", "rows": [
        {"date": "2026-05-13", "product_id": "100001", "work_order_id": "41202656", "operator_id": "NA",
         "start": "2026-05-13 07:00:00", "end": "2026-05-14 07:00:00", "power_seconds": 32140,
         "operation_seconds": 18790, "downtime_seconds": 13350, "load_unload_seconds": 13345, "setting_seconds": 0,
         "std_cycle_seconds": 3600, "actual_cycle_seconds": 3570, "expected_qty": 8, "actual_qty": 9,
         "achievement_pct": 112.5}]}}
    df = build_detail_table("get_work_order_production", raw)
    assert df.iloc[0]["Actual qty"] == 9 and df.iloc[0]["Achievement (%)"] == 112.5 and df.iloc[0]["Power"] == "08:55:40"


def test_part_wise_answer_exports_to_excel_and_pdf():
    response = {"function_name": "get_part_wise_oee", "raw_data": PART, "summary": "Part-wise OEE of HMC -2",
                "arguments": {"machine_id": "_M01", "start_date": "2026-06-19", "end_date": "2026-06-19",
                              "granularity": "shift"}}
    assert generate_excel_report(response)[:2] == b"PK"           # an .xlsx file
    assert generate_pdf_report(response)[:4] == b"%PDF"


def test_utilization_answer_table_carries_utilization_and_the_monthly_output():
    raw = {"state": "SUCCESS", "data": {"machine_id": "_M01", "start_date": "2026-05-01", "end_date": "2026-05-31",
                                        "availability": 100.0, "performance": 7.17, "quality": 99.75, "oee": 7.02,
                                        "utilization": 28.57, "effective_utilization": 15.47,
                                        "capacity_utilization": 58.38, "production_count": 250,
                                        "utilization_basis": {"kind": "factory_data_monthly", "output": 256}}}
    row = build_detail_table("calculate_oee", raw).iloc[0]
    assert row["Utilization (%)"] == 28.57 and row["Parts"] == 250 and row["Monthly report output"] == 256


def test_equal_measures_are_not_dropped_from_the_export():
    """Quality 100% equals availability 100% and OEE equals performance here: both are still separate columns."""
    from dashboard.export_tables import clean_export_table
    df, _ = clean_export_table(build_detail_table("get_part_wise_oee", PART), "excel")
    assert {"Quality (%)", "OEE (%)", "Availability (%)", "Performance (%)"} <= set(df.columns)


def test_a_text_copy_of_a_column_is_still_dropped():
    import pandas as pd
    from dashboard.export_tables import clean_export_table
    df, _ = clean_export_table(pd.DataFrame({"Machine": ["HMC -2", "TC-28"], "Machine name": ["HMC -2", "TC-28"],
                                             "OEE": [40.0, 50.0]}), "excel")
    assert list(df.columns) == ["Machine", "OEE"]
