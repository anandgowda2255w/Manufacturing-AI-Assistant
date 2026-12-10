"""UI integration checks with isolated identities, services and model responses."""
from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from tests.support import test_identities

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


@pytest.fixture
def signed_in(monkeypatch):
    from dashboard import auth_ui
    from llm import llm_handler
    user = test_identities.make_user("admin", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)
    at = AppTest.from_file(str(APP), default_timeout=30).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()
    assert not at.exception
    return at


def test_welcome_submission_and_navigation_preserve_history(signed_in, monkeypatch):
    from llm import ambiguity
    monkeypatch.setattr(ambiguity, "process_query_for_user", lambda **kwargs: {
        "reply": "Test-only assistant response", "pending_state": None})
    at = signed_in
    assert not any((b.key or "").startswith("sugg_") or b.label == "Try it →" for b in at.button)
    assert len(at.chat_input) == 1
    at.chat_input[0].set_value("Explain my production").run()
    assert not at.exception
    messages = list(at.session_state["messages"])
    assert any(m["content"] == "Explain my production" for m in messages)
    for view in ("machine_status", "admin_console", "chat"):
        at.button(key=f"nav_{view}").click().run()
        assert not at.exception
        assert at.session_state["messages"] == messages
    assert len(at.chat_input) == 1


def test_custom_dates_are_empty_until_supplied():
    def harness():
        import streamlit as st
        from dashboard.ui import _render_date_range_controls
        for key, value in {"show_custom_dates": True, "param_start_date": None,
                           "param_end_date": None}.items():
            st.session_state.setdefault(key, value)
        _render_date_range_controls("calculate_oee", {},
                                    {"min_date": "2024-01-01", "max_date": "2024-12-31"}, False)
    at = AppTest.from_function(harness).run()
    assert all(d.value is None for d in at.date_input)
    at.button(key="apply_calculate_oee").click().run()
    assert at.error and at.session_state["param_start_date"] is None
    at.date_input[0].set_value(date(2024, 2, 1))
    at.date_input[1].set_value(date(2024, 2, 7))
    at.button(key="apply_calculate_oee").click().run()
    assert not at.exception
    assert at.session_state["param_start_date"] == "2024-02-01"
    assert at.session_state["param_end_date"] == "2024-02-07"


def test_machine_filter_and_unavailable_counts(signed_in):
    at = signed_in
    at.button(key="nav_machine_status").click().run()
    at.text_input(key="fleet_search").set_value("_FACTORY00001D01M13").run()
    assert not at.exception
    cards = [m.value for m in at.markdown if m.value.startswith('<div class="machine-status-card')]
    assert len(cards) == 1 and ">VTL-1<" in cards[0]           # found by ID, shown by name only
    assert "UNKNOWN" in cards[0]
    assert next(m for m in at.metric if m.label == "Unknown").value == "2"
    assert {"Alarm", "Offline"} <= {m.label for m in at.metric}          # two separate cards


def test_long_chart_retains_all_points():
    from dashboard.charts import _fig_machine_production
    import pandas as pd
    rows = [{"date": d.isoformat(), "production": i} for i, d in
            enumerate(pd.date_range("2024-01-01", periods=90))]
    fig = _fig_machine_production({"daily_data": rows})
    assert len(fig.data[0].x) == 90
    assert sum(fig.data[0].y) == sum(range(90))
    assert fig.layout.xaxis.rangeslider.visible
