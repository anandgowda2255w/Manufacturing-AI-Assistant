"""OEE that cannot be calculated says why, and shows no row of "n/a" cards or an empty chart / table.
Case: VC-9 on 23 June 2026 - 17,229 readings, all status 'B' (no signal), no power-on time or part counter."""
from streamlit.testing.v1 import AppTest

from dashboard.charts import build_detail_table, build_kpis, get_chart_figure
from llm import answer_builder as ab

EMPTY = {k: None for k in ("availability", "performance", "quality", "oee", "utilization", "effective_utilization",
                           "capacity_utilization", "production_count", "rejection_count", "good_count")}
DATA = dict(EMPTY, machine_id="_FACTORY00001D01M04", start_date="2026-06-23", end_date="2026-06-23")
RAW = {"status": "error", "state": "PARTIAL", "reason_code": "TIME_OR_COUNTER_READINGS_MISSING",
       "message": "Records exist but power/cutting/operation time or part-counter readings are missing, so OEE "
                  "cannot be established.", "data": DATA}


def test_answer_says_why():
    text = ab.oee_answer(DATA, RAW, "VC-9 OEE on 23 June 2026", "VC-9")
    assert "cannot be calculated" in text and "no signal" in text and "power-on time" in text
    assert "not available" not in text


def test_unknown_reason_falls_back_to_the_backend_message():
    raw = dict(RAW, reason_code="SOMETHING_ELSE", message="The machine's shift calendar is missing.")
    assert "shift calendar is missing" in ab.oee_answer(DATA, raw, "OEE of VC-9", "VC-9")


def test_no_cards_chart_or_table_without_values():
    assert build_kpis("calculate_oee", RAW) == []
    assert get_chart_figure("calculate_oee", RAW) is None
    assert build_detail_table("calculate_oee", RAW) is None


def _app():
    from dashboard.ui import render_analysis_result
    from tests.test_oee_no_value_reason import RAW
    render_analysis_result({"function_name": "calculate_oee", "raw_data": RAW, "summary": "x", "recommendations": [],
                            "arguments": {"machine_id": "_FACTORY00001D01M04", "start_date": "2026-06-23",
                                          "end_date": "2026-06-23"}}, msg_key=1, user_text="VC-9 OEE on 23 June 2026")


def test_no_signal_answer_gives_factory_datas_zero_and_why():
    data = dict(DATA, oee=0.0, availability=0.0, performance=0.0, quality=100.0, production_count=0.0,
                no_signal=True)
    raw = {"status": "success", "state": "SUCCESS", "data": data}
    text = ab.oee_answer(data, raw, "VC-9 OEE on 23 June 2026", "VC-9")
    assert "0.00%" in text and "sent no signal" in text and "quality 100%" in text


def test_screen_has_no_na_cards_and_no_empty_results_section():
    at = AppTest.from_function(_app).run(timeout=60)
    assert not at.exception
    assert [m.label for m in at.metric] == []
    assert not any("Analysis Results" in md.value for md in at.markdown)
