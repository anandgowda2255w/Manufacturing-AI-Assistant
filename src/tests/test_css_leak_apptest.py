"""
End-to-end proof (via streamlit.testing.v1.AppTest, i.e. the real script
actually running) that the CSS-leaking-as-text bug is fixed on every
page: Chat, Machine Status, and Admin Console. tests/test_css_loading.py
proves the underlying cause (unbalanced <style> tags in load_css()) is
fixed at the string level; this file proves it holds up when the real
app renders each view.
"""

import re
from pathlib import Path

import pytest

from streamlit.testing.v1 import AppTest

from tests.support.test_identities import make_user

_APP_PATH = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"

# A markdown element with text outside any <style> tag that still
# contains CSS-rule-shaped content ("selector { property: value; }") is
# the signature of the bug this file guards against.
_CSS_RULE_SIGNATURE = re.compile(r"\{[^{}]*[a-zA-Z-]+\s*:\s*[^{};]+;")


def _assert_no_leaked_css(at):
    assert not at.exception, list(at.exception)
    leaked = []
    for md in at.markdown:
        value = md.value or ""
        if value.strip().startswith("<style>"):
            # The one legitimate CSS-carrying element - load_css()'s own
            # injected stylesheet - is expected to contain CSS text.
            continue
        if _CSS_RULE_SIGNATURE.search(value):
            leaked.append(value[:200])
    assert not leaked, f"CSS rules rendering as visible text: {leaked}"


@pytest.fixture
def admin_credentials():
    user = make_user("admin", [f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")])
    return user["username"], "test-pass"


@pytest.fixture(autouse=True)
def _mock_factory_data_login_and_app_identity(monkeypatch):
    from dashboard import auth_ui
    from tests.support import test_identities

    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user",
                        lambda username, password: test_identities.get_user_by_username(username)
                        if password == "test-pass" else None)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)


def test_no_css_leak_on_login_page():
    at = AppTest.from_file(str(_APP_PATH), default_timeout=30)
    at.run()
    _assert_no_leaked_css(at)


def test_no_css_leak_on_chat_machine_status_and_admin_console(admin_credentials):
    admin_username, admin_password = admin_credentials

    at = AppTest.from_file(str(_APP_PATH), default_timeout=30)
    at.run()
    at.text_input[0].set_value(admin_username)
    at.text_input[1].set_value(admin_password)
    next(button for button in at.button if button.label == "Sign in").click().run()
    _assert_no_leaked_css(at)  # Chat

    for b in at.sidebar.button:
        if "Machine Status" in b.label:
            b.click().run()
            break
    _assert_no_leaked_css(at)  # Machine Status

    for b in at.sidebar.button:
        if "Admin Console" in b.label:
            b.click().run()
            break
    _assert_no_leaked_css(at)  # Admin Console
