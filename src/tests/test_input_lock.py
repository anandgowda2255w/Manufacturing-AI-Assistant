"""A submitted chat query runs on the NEXT render, after the page has been redrawn with the input disabled."""
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tests.support import test_identities

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


def test_submitted_query_runs_after_ui_is_locked(monkeypatch):
    from dashboard import auth_ui
    from llm import ambiguity, llm_handler
    user = test_identities.make_user("admin", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)

    seen = {}

    def fake_process(**kwargs):
        import streamlit as st
        seen["is_processing"] = st.session_state.is_processing
        seen["queued_query"] = st.session_state.queued_query
        seen["last_message"] = st.session_state.messages[-1]["content"]
        return {"reply": "Test-only assistant response", "pending_state": None}

    monkeypatch.setattr(ambiguity, "process_query_for_user", fake_process)

    at = AppTest.from_file(str(APP), default_timeout=180).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()
    assert not at.exception

    at.chat_input[0].set_value("What is the oee of last month").run()
    assert not at.exception
    # the query ran on the locked pass: busy flag set, query already taken off the queue, user message stored
    assert seen == {"is_processing": True, "queued_query": None, "last_message": "What is the oee of last month"}
    # and afterwards the UI is unlocked, in conversation layout, with the answer stored
    assert at.session_state["is_processing"] is False
    assert at.session_state["queued_query"] is None
    assert [m["content"] for m in at.session_state["messages"]][-2:] == [
        "What is the oee of last month", "Test-only assistant response"]
    assert len(at.chat_input) == 1 and at.chat_input[0].key == "conversation_input" and not at.chat_input[0].disabled


def _sign_in(monkeypatch):
    from dashboard import auth_ui
    from llm import llm_handler
    user = test_identities.make_user("admin", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)
    at = AppTest.from_file(str(APP), default_timeout=180).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()
    assert not at.exception
    return at


def test_input_is_locked_while_a_picker_is_open_and_unlocked_after_cancel(monkeypatch):
    at = _sign_in(monkeypatch)
    at.session_state["messages"] = [{"role": "user", "content": "oee of HMC-2"},
                                    {"role": "assistant", "content": "Which reporting period should I use?"}]
    at.session_state["pending_state"] = {"function": "calculate_oee", "arguments": {"machine_id": "_FACTORY00001D01M13"},
                                         "user_query": "oee of HMC-2"}
    at.run()
    assert not at.exception
    box = at.chat_input[0]
    assert box.disabled and box.placeholder == "Choose an option above or press Cancel to ask something else."
    next(b for b in at.button if b.label == "Cancel").click().run()
    assert not at.exception
    assert at.session_state["pending_state"] is None
    assert not at.chat_input[0].disabled and "Choose an option" not in at.chat_input[0].placeholder


def test_typed_question_is_ignored_while_a_picker_is_open(monkeypatch):
    from llm import ambiguity
    calls = []
    monkeypatch.setattr(ambiguity, "process_query_for_user", lambda **k: calls.append(k) or {"reply": "x"})
    at = _sign_in(monkeypatch)
    at.session_state["messages"] = [{"role": "user", "content": "compare shifts on HMC-2"},
                                    {"role": "assistant", "content": "Which measure?"}]
    at.session_state["pending_state"] = {"choose": {"param": "metric", "options": [("OEE", "oee")]},
                                         "function": "get_shift_analytics", "arguments": {}}
    at.run()
    import pytest
    from streamlit.testing.v1.errors import AppTestError
    assert at.chat_input[0].disabled
    with pytest.raises(AppTestError, match="disabled"):        # a browser user cannot type into it
        at.chat_input[0].set_value("production of VC-9")
    assert not calls and at.session_state["queued_query"] is None
    assert [m["content"] for m in at.session_state["messages"]][-1] == "Which measure?"


def test_run_analysis_executes_after_the_input_is_drawn_disabled(monkeypatch):
    import streamlit as st
    from llm import assistant

    events = []
    real_chat_input = st.chat_input

    def logging_chat_input(*args, **kwargs):
        events.append(("chat_input", kwargs.get("disabled")))
        return real_chat_input(*args, **kwargs)

    def fake_execute(function_name, arguments, user_id, user_query="", on_token=None, pending_state=None):
        events.append(("execute", st.session_state.is_processing))
        return {"reply": "Test-only analysis", "function_name": function_name, "arguments": arguments}

    at = _sign_in(monkeypatch)
    monkeypatch.setattr(st, "chat_input", logging_chat_input)
    monkeypatch.setattr(assistant, "execute_and_respond_for_user", fake_execute)
    at.session_state["pending_state"] = {"function": "calculate_oee", "arguments": {
        "machine_id": "_FACTORY00001D01M13", "start_date": "2026-11-12", "end_date": "2026-11-12"}}
    at.run()
    next(b for b in at.button if b.label == "Run Analysis").click().run()
    assert not at.exception, list(at.exception)

    executed = events.index(("execute", True))
    # the pass that ran the analysis had already drawn the chat input disabled
    assert ("chat_input", True) in events[:executed]
    assert events[executed - 1] == ("chat_input", True)
    assert at.session_state["is_processing"] is False
    assert at.session_state["messages"][-1]["content"] == "Test-only analysis"
