"""Sign-in feedback: a spinner while the password is checked, the first page after sign-in shown in one piece (under a
cover that is removed once the page is drawn), and a session-expired note that hides itself after 10 seconds."""
import inspect
from datetime import datetime, timezone
from pathlib import Path

from streamlit.testing.v1 import AppTest

from dashboard import auth_ui
from dashboard.styles import load_css
from tests.support import test_identities

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


def _patch(monkeypatch, user):
    from llm import llm_handler
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)


def _texts(at):
    return " ".join(str(m.value) for m in at.markdown)


def test_password_check_runs_under_a_signing_in_spinner():
    source = inspect.getsource(auth_ui._render_login_page)
    spinner = source.index('st.spinner("Signing in…")')
    assert spinner < source.index("user = login(")


def test_first_page_after_sign_in_is_complete_and_the_cover_is_gone(monkeypatch):
    user = test_identities.make_user("admin", ["_FACTORY00001D01M13"])
    _patch(monkeypatch, user)
    at = AppTest.from_file(str(APP), default_timeout=180).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()

    assert not at.exception
    assert at.chat_input and at.chat_input[0].key == "welcome_input"
    assert "Signing you in" not in _texts(at)                # cover removed once the page was drawn
    assert auth_ui.SIGN_IN_COVER_FLAG not in at.session_state   # used once

    at.run()                                                  # a later run draws no cover at all
    assert "Signing you in" not in _texts(at)


def test_cover_is_one_element_so_no_old_form_shows_inside_it():
    from dashboard.presentation import sign_in_cover_markup
    markup = sign_in_cover_markup()
    assert markup.startswith('<div class="sign-in-cover"') and "Signing you in…" in markup
    app_source = APP.read_text(encoding="utf-8")
    assert "_SIGN_IN_COVER.markdown(sign_in_cover_markup()" in app_source
    assert ".container(key=\"sign_in_cover\")" not in app_source


def test_cover_is_full_screen_and_above_the_simulator_banner():
    css = load_css()
    rule = css[css.index(".sign-in-cover {"):].split("}", 1)[0]
    assert "position:fixed" in rule and "inset:0" in rule and "background:var(--cos-bg)" in rule
    assert int(rule.split("z-index:")[1].split(";")[0]) > 1000100        # banner z-index


def test_session_expired_note_hides_after_ten_seconds(monkeypatch):
    user = test_identities.make_user("admin", ["_FACTORY00001D01M13"])
    _patch(monkeypatch, user)
    at = AppTest.from_file(str(APP), default_timeout=180)
    long_ago = datetime.now(timezone.utc).timestamp() - auth_ui.SESSION_IDLE_SECONDS - 60
    at.session_state["user"] = user
    at.session_state["server_instance"] = auth_ui._SERVER_INSTANCE_ID
    at.session_state["last_activity"] = long_ago
    at.session_state["login_at"] = long_ago
    at.run()

    assert [w.value for w in at.warning] == ["Your session expired. Please sign in again."]
    css = load_css()
    rule = css[css.index(".st-key-session_expired_note {"):].split("}", 1)[0]
    assert "10s" in rule and "forwards" in rule
    assert "visibility:hidden" in css[css.index("@keyframes cos-hide-note"):]
