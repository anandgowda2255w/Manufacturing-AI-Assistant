"""Sign-in errors are pop-ups (toasts), never page blocks that linger on the chat screen after a later sign-in."""
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tests.support import test_identities

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


def test_wrong_password_shows_a_toast_and_no_error_block(monkeypatch):
    from dashboard import auth_ui
    from llm import llm_handler
    user = test_identities.make_user("admin", ["_DIGIFAC00001D01M13"])
    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", lambda u, p: user if p == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(llm_handler, "check_ollama_status", lambda: False)

    at = AppTest.from_file(str(APP), default_timeout=180).run()
    at.text_input[0].set_value(user["username"])
    at.text_input[1].set_value("wrong")
    next(b for b in at.button if b.label == "Sign in").click().run()
    assert [t.value for t in at.toast] == ["Incorrect username or password."]
    assert not at.error

    at.text_input[1].set_value("test-pass")
    next(b for b in at.button if b.label == "Sign in").click().run()
    assert not at.exception
    assert not at.error and not at.toast
    assert at.chat_input and at.chat_input[0].key == "welcome_input"
