"""Exports of a request that covers every machine the user may access say "whole plant (N machines)"
instead of listing every machine name; hand-picked machines are still listed by name."""
from io import BytesIO

import pytest
from openpyxl import load_workbook

from constants import ALL_AUTHORIZED_MACHINES_KEY
from dashboard.reports import (describe_analysis_request, generate_excel_report, report_file_name,
                               report_metadata)
from llm.assistant import _apply_ranking_authorization_scope
from tests.support.rest_helpers import make_user

ALL = [f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")]
PLANT_FUNCTIONS = ["get_oee_analytics", "get_downtime_analytics", "get_rejection_analytics",
                   "get_plant_production_summary", "get_production_output"]
PERIOD = {"start_date": "2026-10-01", "end_date": "2026-10-31"}


def _all_machines_args():
    return {**PERIOD, "machine_ids": list(ALL), ALL_AUTHORIZED_MACHINES_KEY: True}


# ------------------------------------------------------------------ marker set by the authorization step
@pytest.mark.parametrize("fn", PLANT_FUNCTIONS + ["compare_machine_analytics"])
def test_a_request_without_named_machines_is_marked_as_all_machines(fn):
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M18", "_FACTORY00001D01M21"])
    args = _apply_ranking_authorization_scope(fn, {**PERIOD, "machine_ids": None} if fn == "compare_machine_analytics"
                                              else dict(PERIOD), u["user_id"])
    assert args["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M18", "_FACTORY00001D01M21"]
    assert args[ALL_AUTHORIZED_MACHINES_KEY] is True


def test_a_subset_of_the_users_machines_is_not_marked():
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M18", "_FACTORY00001D01M21"])
    args = _apply_ranking_authorization_scope("get_oee_analytics", {**PERIOD, "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M18"]},
                                              u["user_id"])
    assert args["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M18"]
    assert ALL_AUTHORIZED_MACHINES_KEY not in args


def test_a_stale_marker_is_removed_when_the_scope_narrows():
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M18", "_FACTORY00001D01M21"])
    args = _apply_ranking_authorization_scope(
        "get_oee_analytics", {**PERIOD, "machine_ids": ["_FACTORY00001D01M13"], ALL_AUTHORIZED_MACHINES_KEY: True}, u["user_id"])
    assert ALL_AUTHORIZED_MACHINES_KEY not in args


def test_a_user_with_no_machines_is_not_marked():
    args = _apply_ranking_authorization_scope("get_oee_analytics", dict(PERIOD), make_user("operator")["user_id"])
    assert args["machine_ids"] == [] and ALL_AUTHORIZED_MACHINES_KEY not in args


# ------------------------------------------------------------------ report wording
@pytest.mark.parametrize("fn", PLANT_FUNCTIONS)
def test_plant_reports_name_the_plant_not_every_machine(fn):
    meta = report_metadata(fn, _all_machines_args())
    assert meta["scope"] == "Plant-wide"
    assert meta["machines"] == "All machines (10)"
    sentence = describe_analysis_request(fn, _all_machines_args())
    assert "for the whole plant (10 machines) from 01-Oct-2026 to 31-Oct-2026." in sentence
    assert "VTL-2" not in sentence and "VTL-2" not in meta["machines"]
    assert "_Plant_2026-10-01_to_2026-10-31.pdf" in report_file_name({"function_name": fn,
                                                                     "arguments": _all_machines_args()}, "pdf")


def test_compare_all_reports_name_the_count():
    meta = report_metadata("compare_machine_analytics", _all_machines_args())
    assert meta["machines"] == "All machines (10)"
    assert describe_analysis_request("compare_machine_analytics", _all_machines_args()) == \
        "Compare all 10 machines from 01-Oct-2026 to 31-Oct-2026."


@pytest.mark.parametrize("fn", PLANT_FUNCTIONS)
def test_hand_picked_machines_are_still_listed_by_name(fn):
    args = {**PERIOD, "machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18", "_FACTORY00001D01M20"]}
    meta = report_metadata(fn, args)
    assert meta["scope"] == "Selected machines"
    assert "VTL-1" in meta["machines"] and "VTL-4" in meta["machines"]
    assert report_file_name({"function_name": fn, "arguments": args}, "pdf").count("4-machines") == 1


def test_excel_summary_sheet_uses_the_plant_wording():
    response = {"function_name": "get_downtime_analytics", "arguments": _all_machines_args(),
                "raw_data": {"status": "success", "state": "SUCCESS", "data": {}},
                "summary": "Plant downtime summary.", "recommendations": [], "error": False}
    workbook = load_workbook(BytesIO(generate_excel_report(response)), data_only=True)
    cells = " ".join(str(c.value) for row in workbook["Summary"].iter_rows() for c in row if c.value is not None)
    assert "All machines (10)" in cells and "Plant-wide" in cells
    assert "whole plant (10 machines)" in cells
    assert "VTL-2" not in cells
