"""A utilization question: the sentence keeps its subject, the cards show utilization, and PDF / Excel are offered.
Values: NOVA-02, 23 June 2026 (FactoryDB Daily And OEE: utilization 69.52%, OEE 73.27%, 79 parts)."""
from streamlit.testing.v1 import AppTest

from branding import neutral
from dashboard.charts import build_kpis

DATA = {"machine_id": "_FACTORY00001D01M02", "start_date": "2026-06-23", "end_date": "2026-06-23", "oee": 73.27,
        "availability": 100.0, "performance": 73.27, "quality": 100.0, "utilization": 69.52,
        "effective_utilization": 64.47, "capacity_utilization": 69.52, "production_count": 79}
RAW = {"status": "success", "state": "SUCCESS", "data": DATA}


def test_also_reports_keeps_its_subject():
    text = neutral("The utilization of NOVA-02 was 69.52%. FactoryDB also reports an effective utilization of 64.47%.")
    assert ". The system also reports an effective utilization" in text


def test_utilization_question_shows_utilization_cards():
    labels = [k[0] for k in build_kpis("calculate_oee", RAW, "utilization")]
    assert labels == ["Utilization", "Effective utilization", "Capacity utilization", "Parts"]
    assert build_kpis("calculate_oee", RAW, "utilization")[0][1] == "69.52%"
    assert [k[0] for k in build_kpis("calculate_oee", RAW)] == ["OEE", "Availability", "Performance", "Quality"]


def _app():
    import sys
    sys.path.insert(0, ".")
    from dashboard.ui import render_analysis_result
    from tests.test_utilization_answer_ui import RAW
    response = {"function_name": "calculate_oee", "raw_data": RAW, "summary": "Utilization of NOVA-02 was 69.52%.",
                "arguments": {"machine_id": "_FACTORY00001D01M02", "requested_metric": "utilization",
                              "start_date": "2026-06-23", "end_date": "2026-06-23"},
                "recommendations": []}
    render_analysis_result(response, msg_key=1, user_text="What was the utilization of NOVA-02 on 23 June 2026?")


def test_utilization_answer_offers_pdf_and_excel():
    at = AppTest.from_function(_app).run(timeout=60)
    assert not at.exception
    labels = [m.label for m in at.metric]
    assert labels[:3] == ["Utilization", "Effective utilization", "Capacity utilization"]
    buttons = [b.proto.label for b in at.get("download_button")]
    assert any("PDF" in b for b in buttons) and any("Excel" in b for b in buttons)
