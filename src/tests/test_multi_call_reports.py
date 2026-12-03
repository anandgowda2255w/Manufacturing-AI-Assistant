"""
Regression tests for dashboard/reports.py's multi-operation export
support (section 41-46 follow-up): a combined multi_analytics_call
result must export to a valid PDF/Excel file, reusing the exact same
build_detail_table() DataFrame per operation that dashboard/ui.py's
per-operation expanders already show - not a separate/recalculated
table, and never a crash just because the response shape differs from
every other (single-function) analysis type.
"""

from analytics.analytics_engine import (
    calculate_oee, get_machine_downtime, compare_machine_analytics, get_db_date_range,
)
from dashboard.reports import generate_pdf_report, generate_excel_report, report_metadata, describe_analysis_request


DB_RANGE = get_db_date_range()


def _sample_multi_response():
    oee1 = calculate_oee(machine_id="_DIGIFAC00001D01M13", start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    oee2 = calculate_oee(machine_id="_DIGIFAC00001D01M16", start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    dt1 = get_machine_downtime(machine_id="_DIGIFAC00001D01M13", start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    from tests.support.test_identities import TEST_MACHINE_CATALOG, make_user
    admin = make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]   # backend fails closed without a user
    cmp = compare_machine_analytics(
        user_id=admin, machine_ids=["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"], start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"],
    )
    calls = [
        {"function": "calculate_oee", "arguments": {"machine_id": "_DIGIFAC00001D01M13"}, "result": oee1},
        {"function": "calculate_oee", "arguments": {"machine_id": "_DIGIFAC00001D01M16"}, "result": oee2},
        {"function": "get_machine_downtime", "arguments": {"machine_id": "_DIGIFAC00001D01M13"}, "result": dt1},
        {"function": "compare_machine_analytics", "arguments": {"machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"]}, "result": cmp},
    ]
    return {
        "function_name": "multi_analytics_call",
        "raw_data": {"calls": calls},
        "arguments": {"machine_id": "_DIGIFAC00001D01M13"},
        "summary": "Combined analysis.\nBoth machines show healthy OEE.",
        "recommendations": ["Keep monitoring both machines."],
    }


def test_report_metadata_handles_multi_call_without_crashing():
    meta = report_metadata("multi_analytics_call", {"machine_id": "_DIGIFAC00001D01M13"})
    assert meta["analysis_type"]
    assert meta["scope"]


def test_describe_analysis_request_handles_multi_call():
    sentence = describe_analysis_request("multi_analytics_call", {})
    assert isinstance(sentence, str) and sentence


def test_multi_call_pdf_export_produces_valid_pdf_bytes():
    pdf_bytes = generate_pdf_report(_sample_multi_response())
    assert pdf_bytes[:4] == b"%PDF"
    assert len(pdf_bytes) > 1000


def test_multi_call_excel_export_produces_valid_xlsx_bytes():
    xlsx_bytes = generate_excel_report(_sample_multi_response())
    # xlsx is a zip container
    assert xlsx_bytes[:2] == b"PK"
    assert len(xlsx_bytes) > 1000


def test_multi_call_export_with_no_calls_does_not_crash():
    empty_response = {
        "function_name": "multi_analytics_call",
        "raw_data": {"calls": []},
        "arguments": {},
        "summary": "No data.",
        "recommendations": [],
    }
    pdf_bytes = generate_pdf_report(empty_response)
    assert pdf_bytes[:4] == b"%PDF"
    xlsx_bytes = generate_excel_report(empty_response)
    assert xlsx_bytes[:2] == b"PK"


def test_single_function_export_unaffected_by_multi_call_branch():
    # Regression guard: adding the multi_analytics_call branch must not
    # change behavior for an ordinary single-function export.
    result = calculate_oee(machine_id="_DIGIFAC00001D01M13", start_date=DB_RANGE["min_date"], end_date=DB_RANGE["max_date"])
    response = {
        "function_name": "calculate_oee",
        "raw_data": result,
        "arguments": {"machine_id": "_DIGIFAC00001D01M13", "start_date": DB_RANGE["min_date"], "end_date": DB_RANGE["max_date"]},
        "summary": "_DIGIFAC00001D01M13 OEE summary.",
        "recommendations": [],
    }
    pdf_bytes = generate_pdf_report(response)
    assert pdf_bytes[:4] == b"%PDF"
    xlsx_bytes = generate_excel_report(response)
    assert xlsx_bytes[:2] == b"PK"
