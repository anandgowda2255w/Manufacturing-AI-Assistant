"""P3 fail-closed policy shared by REST and chatbot entry points."""
import pytest

from backend import authorization
from llm.assistant import _apply_ranking_authorization_scope, _validate_machine_authorization


@pytest.fixture(autouse=True)
def reset_permission_provider():
    previous = authorization._permission_provider
    yield
    authorization.configure_permission_provider_for_testing(previous)


def test_chatbot_machine_access_uses_the_shared_assignment_policy(monkeypatch):
    authorization.configure_permission_provider_for_testing(lambda subject: {"M-1"} if subject == "42" else set())
    assert _validate_machine_authorization("calculate_oee", {"machine_id": "M-1"}, 42) is None
    assert "not authorized" in _validate_machine_authorization(
        "calculate_oee", {"machine_id": "M-2"}, 42
    )
    scoped = _apply_ranking_authorization_scope("get_oee_analytics", {}, 42)
    assert scoped["machine_ids"] == ["M-1"]


def test_chatbot_provider_failure_denies_single_machine_and_plant_scope():
    def unavailable(_subject):
        raise RuntimeError("FactoryDB permission query failed")
    authorization.configure_permission_provider_for_testing(unavailable)
    assert "not authorized" in _validate_machine_authorization(
        "calculate_oee", {"machine_id": "M-1"}, 42
    )
    assert _apply_ranking_authorization_scope("get_oee_analytics", {}, 42)["machine_ids"] == []


def test_mfgai_admin_role_does_not_grant_factory_data_access():
    authorization.configure_permission_provider_for_testing(None)
    assert authorization.get_authorized_machine_ids(42) == set()
    assert not authorization.is_machine_authorized(42, "M-1")
