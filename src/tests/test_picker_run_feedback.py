"""Test run 24 Nov 2026: after a period/machine choice the refine panel stayed on screen (greyed out) while the
analysis ran, with the answer streaming in below it - the picker looked as if it had come back and the click not
taken. Now the choice is echoed in the chat as the reader's reply the moment the run starts, the panel is not drawn
while the run is busy, and once the answer is in only the question and its answer remain."""
from pathlib import Path
from types import SimpleNamespace

import streamlit as st
from streamlit.testing.v1 import AppTest

from dashboard import ui
from tests.support import test_identities

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
_NAMES = SimpleNamespace(get_name=lambda m: {"_DIGIFAC00001D01M13": "VC-38", "_DIGIFAC00001D01M16": "STAR-02"}.get(m, m))


def test_choice_summary_names_period_machines_and_dates():
    args = {"machine_ids": ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"], "start_date": "2026-11-16", "end_date": "2026-11-22"}
    assert ui.choice_summary(args, "Last 7 Days", _NAMES) == "Last 7 Days · VC-38, STAR-02 · 2026-11-16 → 2026-11-22"


def test_choice_summary_many_machines_one_day_and_all_machines():
    many = {"machine_ids": [f"_DIGIFAC00001D01M{i:02}" for i in range(37)], "start_date": "2026-11-23", "end_date": "2026-11-23"}
    assert ui.choice_summary(many, None, _NAMES) == "37 machines · 2026-11-23"
    plant = {"all_authorized_machines": True, "start_date": "2026-11-23", "end_date": "2026-11-23"}
    assert ui.choice_summary(plant, "Yesterday", _NAMES) == "Yesterday · all machines · 2026-11-23"


def test_the_period_label_is_used_only_while_its_dates_are_unchanged(monkeypatch):
    monkeypatch.setattr(st, "session_state", {"param_period_label": ("Last 7 Days", "2026-11-18", "2026-11-24")})
    assert ui.period_label({"start_date": "2026-11-18", "end_date": "2026-11-24"}) == "Last 7 Days"
    assert ui.period_label({"start_date": "2026-11-01", "end_date": "2026-11-24"}) is None


def test_a_period_click_echoes_the_choice_and_the_panel_is_gone_when_answered(monkeypatch):
    from dashboard import auth_ui
    from llm import ambiguity, assistant, llm_handler
    user = test_identities.make_user("admin", ["_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16"])
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)

    def ask_for_period(**kwargs):
        return {"reply": "Which reporting period should I use? Choose one below.", "needs_params": True,
                "needs_dates": True, "is_clarification": True,
                "pending_state": {"function": "get_plant_production_summary", "arguments": {},
                                  "user_query": "plant production"}, "arguments": {}}
    monkeypatch.setattr(ambiguity, "process_query_for_user", ask_for_period)

    seen = {}

    def run(function_name, arguments, user_id, **kwargs):
        seen["echo"] = dict(st.session_state.messages[-1])
        seen["busy"] = st.session_state.is_processing
        return {"reply": "The plant produced 1,515 parts.", "function_name": function_name, "arguments": arguments,
                "raw_data": {"status": "success", "data": {}}, "recommendations": [], "pending_state": None}
    monkeypatch.setattr(assistant, "execute_and_respond_for_user", run)

    at = AppTest.from_file(str(APP), default_timeout=180).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()
    at.chat_input[0].set_value("plant production").run()
    assert not at.exception
    next(b for b in at.button if b.label == "Yesterday").click().run()
    assert not at.exception

    # while the analysis ran, the reader's choice was already in the chat as their reply
    assert seen["busy"] is True
    assert seen["echo"]["role"] == "user" and seen["echo"]["content"].startswith("Yesterday")
    # afterwards: no panel, only the question and the answer
    labels = [b.label for b in at.button]
    assert "Yesterday" not in labels and "Run Analysis" not in labels
    contents = [m["content"] for m in at.session_state.messages]
    assert contents[-2:] == ["plant production", "The plant produced 1,515 parts."]
