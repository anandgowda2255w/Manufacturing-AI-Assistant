"""Users never see the data system's internal brand: the product name and the neutral wording come from one
configuration place (branding.py); machine IDs and settings names are never changed."""
import pytest

import branding
from branding import neutral, neutral_deep


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.delenv("MFGAI_PRODUCT_NAME", raising=False)
    monkeypatch.delenv("MFGAI_SOURCE_SYSTEM_NAME", raising=False)


@pytest.mark.parametrize("text,expected", [
    ("FactoryDB counted 722 parts.", "The system counted 722 parts."),
    ("taken from FactoryDB's Program Mapping Sheet.", "taken from the system's Program Mapping Sheet."),
    ("Data source: FactoryDB plant data", "Data source: plant data"),
    ("FactoryDB alarm records, all machines", "alarm records, all machines"),
    ("FactoryDB-recorded setup duration", "recorded setup duration"),
    ("a usable cycle time in FactoryDB (std cycle time NA).", "a usable cycle time in the system (std cycle time NA)."),
    ("This reflects how FactoryDB behaves (FactoryDB behaviour).",
     "This reflects how the system behaves (the system's behaviour)."),
    ("- FactoryDB report windows include both timestamps.", "- report windows include both timestamps."),
    ("MFGAI does not duplicate FactoryDB users.", "Manufacturing AI Assistant does not duplicate users."),
])
def test_user_text_uses_neutral_wording(text, expected):
    assert neutral(text) == expected


@pytest.mark.parametrize("text", [
    "Machine HMC -2 (_FACTORY00001D01M01) is idle.",
    "Set MFGAI_DATA_SOURCE=simulated and MFGAI_FACTORY_DSN.",
    "OEE of HMC-2 yesterday was 47.51%.",
])
def test_ids_settings_and_plain_text_are_unchanged(text):
    assert neutral(text) == text


def test_names_come_from_configuration(monkeypatch):
    monkeypatch.setenv("MFGAI_PRODUCT_NAME", "Plant Copilot")
    monkeypatch.setenv("MFGAI_SOURCE_SYSTEM_NAME", "the MES")
    assert branding.product_name() == "Plant Copilot"
    assert neutral("FactoryDB counted 5 parts; MFGAI answered.") == "The MES counted 5 parts; Plant Copilot answered."


def test_responses_are_cleaned_but_machine_ids_kept():
    response = {"reply": "FactoryDB counted 5 parts.", "arguments": {"machine_id": "_FACTORY00001D01M07",
                                                                  "calculation_method_label": "FactoryDB Production screen"},
                "raw_data": {"warnings": ["FactoryDB behaviour applies."], "data": {"machine_id": "_FACTORY00001D01M07"}}}
    out = neutral_deep(response)
    assert out["reply"] == "The system counted 5 parts."
    assert out["arguments"] == {"machine_id": "_FACTORY00001D01M07", "calculation_method_label": "Production screen"}
    assert out["raw_data"]["warnings"] == ["The system's behaviour applies."]
    assert out["raw_data"]["data"]["machine_id"] == "_FACTORY00001D01M07"


def test_chat_answers_for_users_are_cleaned(monkeypatch):
    from llm import assistant
    monkeypatch.setattr(assistant, "_process_query_for_user",
                        lambda *a, **k: {"reply": "FactoryDB counted 9 parts.", "summary": "FactoryDB counted 9 parts."})
    out = assistant.process_query_for_user("production of HMC-2 yesterday", user_id=1)
    assert out["reply"] == out["summary"] == "The system counted 9 parts."


def test_exports_print_the_product_name_and_no_brand(monkeypatch):
    from io import BytesIO
    from openpyxl import load_workbook
    from dashboard.reports import generate_excel_report
    monkeypatch.setenv("MFGAI_PRODUCT_NAME", "Plant Copilot")
    response = {"function_name": "get_downtime_analytics",
                "arguments": {"start_date": "2026-05-10", "end_date": "2026-05-10",
                              "calculation_method_label": "FactoryDB reporting/OEE"},
                "raw_data": {"status": "success", "state": "SUCCESS", "data": {}},
                "summary": "FactoryDB recorded 3 hours of downtime.", "recommendations": [], "error": False}
    wb = load_workbook(BytesIO(generate_excel_report(response)), data_only=True)
    cells = " ".join(str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value is not None)
    assert "Plant Copilot" in cells and "The system recorded 3 hours of downtime." in cells
    assert "factory" not in cells.lower()
