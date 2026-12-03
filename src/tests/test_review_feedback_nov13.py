"""Reviewer feedback (2026-11-13): generic name, status questions and answers, Machine Status details, utilization
comparison, scope choice buttons and report exports."""
import json
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from dashboard import charts
from dashboard.presentation import APP_NAME
from llm import answer_builder as ab


def test_one_generic_name_on_every_screen():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "dashboard"
    for name in ("presentation.py", "app.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "COSMOS" not in text.replace("COSMOS_", ""), name
    assert APP_NAME == "Manufacturing AI Assistant"


def test_alarm_or_offline_question_is_a_status_request():
    from llm.function_selector import _current_state_selection
    with patch("llm.function_selector.extract_machine_mentions", return_value=[]):
        sel = _current_state_selection("Which machines are in alarm or offline?")
        assert sel["function"] == "get_current_machine_status" and sel["arguments"]["states"] == ["ALARM", "OFFLINE"]
        assert _current_state_selection("which machines are stopped")["arguments"].get("only_stopped")
        assert _current_state_selection("which machines are running")["arguments"].get("only_running")


ROWS = [{"machine_id": f"M{i}", "machine_name": f"MC-{i}", "status": "SUCCESS", "state": s,
         "status_duration_seconds": 300, "program": "O9004", "age_seconds": 2,
         "alarm_code": "5245" if s == "ALARM" else "-1"}
        for i, s in enumerate(["WORKING"] * 3 + ["IDLE"] * 2 + ["ALARM", "OFFLINE"])]


def test_state_filter_answer_names_the_matching_machines():
    text = ab.status_filter_answer(ROWS[5:], str, "states", checked=7, states=["ALARM", "OFFLINE"])
    assert "2 of 7 machines are in alarm or offline right now" in text
    assert "MC-5 (alarm 5245)" in text and "MC-6" in text


def test_all_machines_status_is_counts_plus_attention_not_37_sentences():
    text = ab.status_answer(ROWS, str)
    assert text.startswith("**Current status of 7 machines: 3 running, 2 idle, 1 in alarm and 1 offline.**")
    assert "In alarm: MC-5 (alarm 5245)." in text and "Offline: MC-6." in text and "MC-0" not in text
    kpis = dict((k, v) for k, v, _ in charts.build_kpis("get_current_machine_status", {"data": ROWS}))
    assert kpis["Running"] == "3" and kpis["In alarm"] == "1" and kpis["Offline"] == "1"
    table = charts.build_detail_table("get_current_machine_status", {"data": ROWS})
    assert list(table.columns) == ["Machine", "State", "In this state", "Program", "Last update"]


def test_sidebar_label_counts_machines_instead_of_listing_them():
    from dashboard.ui import analysis_label
    with patch("dashboard.ui.get_resolver") as resolver:
        resolver.return_value.get_name = lambda m: m
        assert analysis_label("get_current_machine_status",
                              {"machine_ids": [f"M{i}" for i in range(37)]}) == "Machine Status — 37 machines"


def test_machine_details_show_only_what_applies_to_the_state():
    from dashboard.ui import _machine_details
    working = {"state": "WORKING", "program": "O9004", "downtime_name": "No Load(M8)", "alarm_code": "-1",
               "status_duration": "00:01:40", "current_part_count": 16, "target_part_count": 105,
               "last_history_timestamp": "2026-11-13T10:27:05"}
    fields = {r["Field"] for r in _machine_details(working)}
    assert "Downtime reason" not in fields and "Alarm code" not in fields and "Last updated" in fields
    idle = dict(working, state="IDLE")
    assert "Downtime reason" in {r["Field"] for r in _machine_details(idle)}


def test_utilization_question_compares_utilization_with_every_machine_labelled():
    assert ab.compare_metrics("Which machine has the lowest utilization?") == ["utilization"]
    rows = [{"machine_id": f"M{i}", "machine_name": f"MC-{i}", "utilization": 40.0 + i} for i in range(12)]
    fig = charts._fig_comparison(rows, {"presentation": {"compare_metrics": ["utilization"]}})
    assert fig.data[0].orientation == "h" and len(fig.data[0].y) == 12 and fig.data[0].y[0] == "MC-0"
    text = ab.comparison_answer(rows, {}, "Which machine has the lowest utilization?", str)
    assert text.startswith("**MC-0** has the lowest utilization (40.00%); the highest is MC-11 (51.00%)")


def test_scope_choice_is_two_buttons_then_cancel():
    def harness():
        from dashboard.ui import render_analysis_type_selector
        render_analysis_type_selector({"selection_type": "oee", "_nonce": "n1", "arguments": {}})
    at = AppTest.from_function(harness, default_timeout=60).run()
    assert [b.label for b in at.button] == ["OEE for a Specific Machine", "Plant-wide OEE", "Cancel"]
    assert not at.radio


def test_report_file_name_and_text():
    from dashboard.reports import _pdf_markup, report_file_name, report_text
    resp = {"function_name": "calculate_oee", "arguments": {"machine_id": "_DIGIFAC00001D01M24", "start_date": "2026-11-12",
                                                            "end_date": "2026-11-12"}}
    with patch("dashboard.reports._machine_label", return_value="TC-28 (_DIGIFAC00001D01M07)"):
        assert report_file_name(resp, "pdf") == "OEE_TC-28_2026-11-12.pdf"
    assert _pdf_markup("**OEE for TC-28** is **45.40%**.") == "<b>OEE for TC-28</b> is <b>45.40%</b>."
    assert "U-02" not in report_text("counted in both days (U-02).") and "(U-02)" not in ab.strip_internal_codes(
        "x (U-02)")
