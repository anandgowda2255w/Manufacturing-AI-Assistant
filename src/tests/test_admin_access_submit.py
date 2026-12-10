"""MFGAI does not edit or duplicate FactoryDB roles and machine permissions."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from dashboard import auth_ui
from tests.support import test_identities

APP_PATH = Path(__file__).resolve().parent / "support" / "admin_access_app.py"


@pytest.fixture
def admin_operator(monkeypatch):
    admin = test_identities.make_user("admin", ["_FACTORY00001D01M13"])
    operator = test_identities.make_user("operator")
    return admin, operator


def _run(admin):
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.session_state["user"] = admin
    at.run()
    assert not at.exception, list(at.exception)
    return at


def test_admin_sees_factory_data_authorization_notice_and_no_write_controls(admin_operator):
    admin, _operator = admin_operator
    at = _run(admin)
    text = " ".join(item.value for item in at.info)
    assert "where they are managed" in text and "FactoryDB" not in text
    assert not [b for b in at.button if b.label == "Save access"]
    assert not at.multiselect
    assert not at.selectbox


def test_non_admin_cannot_access_the_admin_notice(admin_operator):
    _, operator = admin_operator
    at = _run(operator)
    assert not any("where they are managed" in (item.value or "") for item in at.info)
