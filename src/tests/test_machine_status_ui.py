"""Machine Status page (dashboard/ui.py render_machine_status_page) with the provider architecture.

Status rows come from a TEST-ONLY synthetic Dashboard source (tests/support); MFGAI itself has no simulation and the
page has no simulation badge or status controls.
"""
from datetime import timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from backend import manufacturing_source
from factory_data.live_provider import UnavailableLiveStatusProvider
from tests.support.fake_factory_data import SYNTHETIC_NOW, make_service
from tests.support.test_identities import make_user

_APP_PATH = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"


@pytest.fixture
def admin_credentials():
    user = make_user("admin", [f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")])
    return user["username"], "test-pass"


@pytest.fixture
def operator_with_m001():
    return make_user("operator", ["_FACTORY00001D01M13"])


@pytest.fixture(autouse=True)
def _test_only_factory_data_login(monkeypatch):
    """AppTest login double backed by transient identities, never local passwords."""
    from dashboard import auth_ui
    from tests.support import test_identities

    def authenticate(username, password):
        if password != "test-pass":
            return None
        return test_identities.get_user_by_username(username)

    monkeypatch.setattr(auth_ui.login_guard.auth, "authenticate_user", authenticate)
    monkeypatch.setattr(auth_ui, "get_user_by_id", test_identities.get_user_by_id)


def _fresh_service():
    """A service whose history is 5 s old, so database-mode status is CURRENT."""
    svc = make_service()
    svc.repo.latest_history_timestamp = lambda machine_id: SYNTHETIC_NOW - timedelta(seconds=5)
    return svc


def _login(at, username, password):
    at.text_input[0].set_value(username)
    at.text_input[1].set_value(password)
    next(button for button in at.button if button.label == "Sign in").click().run()
    assert not at.exception, list(at.exception)


def _open_status_page(at):
    for b in at.sidebar.button:
        if "Machine Status" in b.label:
            b.click().run()
            return
    raise AssertionError("Machine Status nav button not found")


def _cards(at):
    return [m.value for m in at.markdown if '<div class="machine-status-card' in (m.value or "")]


# cards show the configured machine name only (no internal ID); _FACTORY00001D01M13 is "VTL-1" in the test data
M001_NAME = "VTL-1"


def _card(at, machine_name):
    return next(c for c in _cards(at) if f">{machine_name}<" in c)


def _start(user, pw):
    at = AppTest.from_file(str(_APP_PATH), default_timeout=30)
    at.run()
    _login(at, user, pw)
    _open_status_page(at)
    return at


def test_page_has_no_simulation_badge_or_status_controls(admin_credentials, monkeypatch):
    # real plant data: an empty value is kept by load_dotenv, so a local .env saying "simulated" does not apply
    monkeypatch.setenv("MFGAI_DATA_SOURCE", "")
    at = _start(*admin_credentials)
    text = " ".join(m.value for m in at.markdown) + " ".join(c.value for c in at.caption)
    assert "simulat" not in text.lower()
    assert "Updated at" in text
    assert not [b for b in at.button if (b.key or "").startswith("status_")]


def test_simulated_source_shows_the_notice_on_the_page(admin_credentials, monkeypatch):
    monkeypatch.setenv("MFGAI_DATA_SOURCE", "simulated")
    at = _start(*admin_credentials)
    assert any("Simulated data" in (m.value or "") for m in at.markdown)


def test_fresh_database_status_is_shown_on_the_card(admin_credentials):
    svc = _fresh_service()
    manufacturing_source.set_service_for_testing(svc)
    expected = svc.machine_status("_FACTORY00001D01M13").data["state"]
    at = _start(*admin_credentials)
    card = _card(at, M001_NAME)
    assert expected in card and "UNKNOWN" not in card and "_FACTORY" not in card


def test_status_that_cannot_be_confirmed_is_not_shown_as_a_state(admin_credentials):
    at = _start(*admin_credentials)                          # default fake: freshness cannot be established
    card = _card(at, M001_NAME)
    assert "UNKNOWN" in card and "WORKING" not in card


def test_operator_sees_only_their_machine_and_no_controls(operator_with_m001):
    at = _start(operator_with_m001["username"], "test-pass")
    assert not [b for b in at.button if (b.key or "").startswith("status_")]
    cards = _cards(at)
    assert len(cards) == 1 and f">{M001_NAME}<" in cards[0]


def test_with_no_status_provider_nothing_is_shown_as_running(admin_credentials):
    svc = make_service()
    svc.live = UnavailableLiveStatusProvider()
    manufacturing_source.set_service_for_testing(svc)
    at = _start(*admin_credentials)
    card = _card(at, M001_NAME)
    assert "UNKNOWN" in card and "RUNNING" not in card and "WORKING" not in card
    assert "no machine-status source is connected" in " ".join(c.value for c in at.caption).lower()


@pytest.mark.real_source
def test_when_the_database_is_unreachable_the_dashboard_stops_with_a_controlled_error(admin_credentials):
    at = AppTest.from_file(str(_APP_PATH), default_timeout=30)
    at.run()
    _login(at, *admin_credentials)
    assert not at.exception, list(at.exception)
    errors = " ".join(e.value for e in at.error)
    assert "The manufacturing database is unavailable" in errors and "FactoryDB" not in errors
    infos = " ".join(i.value for i in at.info)
    assert "diagnose" in infos and "MFGAI_FACTORY_DSN" in infos
    assert _cards(at) == []
