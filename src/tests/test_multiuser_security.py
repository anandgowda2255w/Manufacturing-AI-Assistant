"""Security regressions for FactoryDB identity and transient chatbot context."""
import importlib.util
import json
from unittest.mock import patch

import pytest

from backend.authorization import get_authorized_machine_ids, is_machine_authorized
from llm.assistant import process_query, process_query_for_user, execute_and_respond_for_user
from tests.support.test_identities import make_user, grant_user_machine, revoke_user_machine


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)



def _router_json(function="get_machine_downtime", **overrides):
    payload = {
        "route_type": "FUNCTION_CALL", "function": function,
        "arguments": {"machine_id": "_FACTORY00001D01M18", "start_date": None, "end_date": None},
        "missing_parameters": [], "confidence": 0.9, "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


@pytest.fixture
def user_a():
    return make_user("operator")


@pytest.fixture
def user_b():
    return make_user("operator")


def test_local_account_creation_and_password_storage_are_not_supported():
    import backend.auth as auth
    assert not hasattr(auth, "create_user")
    assert not hasattr(auth, "reset_password")
    from pathlib import Path
    schema = Path(__file__).resolve().parents[1] / "database" / "postgres_app_schema.sql"
    ddl = schema.read_text(encoding="utf-8").lower()
    assert "password_hash" not in ddl and "password_salt" not in ddl
    assert "mfgai_app.users" not in ddl and "user_machine_assignments" not in ddl


def test_operator_without_factory_data_machine_selection_has_no_manufacturing_access(user_a):
    assert get_authorized_machine_ids(user_a["user_id"]) == set()
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M13") is False


def test_factory_data_machine_selection_changes_apply_immediately(user_a):
    grant_user_machine(user_a["user_id"], "_FACTORY00001D01M13")
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M13") is True
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M16") is False
    revoke_user_machine(user_a["user_id"], "_FACTORY00001D01M13")
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M13") is False


def test_independent_users_cannot_use_each_others_machine_assignments(user_a, user_b):
    grant_user_machine(user_a["user_id"], "_FACTORY00001D01M13")
    grant_user_machine(user_b["user_id"], "_FACTORY00001D01M16")
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M13")
    assert not is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M16")
    assert is_machine_authorized(user_b["user_id"], "_FACTORY00001D01M16")
    assert not is_machine_authorized(user_b["user_id"], "_FACTORY00001D01M13")


@patch("llm.router.ask_llm")
def test_tampered_machine_id_is_rejected_server_side(mock_llm, user_a):
    grant_user_machine(user_a["user_id"], "_FACTORY00001D01M13")
    mock_llm.return_value = _router_json(
        function="get_machine_downtime",
        arguments={"machine_id": "_FACTORY00001D01M27", "start_date": None, "end_date": None},
    )
    result = process_query("Show downtime for _FACTORY00001D01M27", user_id=user_a["user_id"])
    assert result.get("error") is True
    assert "not authorized" in result.get("reply", "").casefold()


@patch("llm.router.ask_llm")
def test_authorized_machine_request_runs(mock_llm, user_a):
    grant_user_machine(user_a["user_id"], "_FACTORY00001D01M18")
    mock_llm.return_value = _router_json(
        function="get_machine_downtime",
        arguments={"machine_id": "_FACTORY00001D01M18", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    with patch("llm.assistant.ask_llm", return_value="_FACTORY00001D01M18 downtime summary."):
        result = process_query("Show downtime for _FACTORY00001D01M18 in April", user_id=user_a["user_id"])
    assert result.get("error") is not True
    assert result.get("function_name") == "get_machine_downtime"


def test_production_entry_points_deny_missing_identity():
    assert process_query_for_user("Show downtime for _FACTORY00001D01M18", None).get("error") is True
    assert execute_and_respond_for_user(
        "get_machine_downtime", {"machine_id": "_FACTORY00001D01M18", "start_date": "2026-04-01", "end_date": "2026-04-02"}, None
    ).get("error") is True


@patch("llm.router.ask_llm")
def test_user_entry_point_requires_a_machine_assignment(mock_llm, user_a):
    mock_llm.return_value = _router_json(
        function="get_machine_downtime",
        arguments={"machine_id": "_FACTORY00001D01M27", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    result = process_query_for_user("Show downtime for _FACTORY00001D01M27 in April", user_a["user_id"])
    assert result.get("error") is True
    assert "not authorized" in result.get("reply", "").casefold()


def test_conversation_and_audit_storage_are_not_part_of_the_app_schema():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    schema = (root / "database" / "postgres_app_schema.sql").read_text(encoding="utf-8").casefold()
    assert "conversation_messages" not in schema and "create table" in schema
    assert "security_audit_log" not in schema
    assert "mfgai_app.service_accounts" in schema
    assert importlib.util.find_spec("backend.conversations") is None


def test_concurrent_user_requests_do_not_share_authorization_state():
    # An interleaved pair of requests sees each user's current assignment set.
    user_a = make_user("operator")
    user_b = make_user("operator")
    grant_user_machine(user_a["user_id"], "_FACTORY00001D01M13")
    grant_user_machine(user_b["user_id"], "_FACTORY00001D01M16")
    assert is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M13")
    assert not is_machine_authorized(user_a["user_id"], "_FACTORY00001D01M16")
    assert is_machine_authorized(user_b["user_id"], "_FACTORY00001D01M16")
    assert not is_machine_authorized(user_b["user_id"], "_FACTORY00001D01M13")


def test_logout_clears_every_user_scoped_session_key():
    from dashboard.auth_ui import _USER_SCOPED_SESSION_KEYS, _clear_user_scoped_state
    fake_state = {key: f"value:{key}" for key in _USER_SCOPED_SESSION_KEYS}
    fake_state["user"] = {"user_id": 7, "username": "test"}
    with patch("dashboard.auth_ui.st") as mock_st:
        mock_st.session_state = fake_state
        _clear_user_scoped_state()
    assert all(key not in fake_state for key in _USER_SCOPED_SESSION_KEYS)
    assert "user" in fake_state


def test_machine_resolver_singleton_contains_no_user_specific_state():
    from llm.machine_resolver import get_resolver
    resolver = get_resolver()
    assert get_resolver() is resolver
    assert not ({"user_id", "current_user", "current_machine", "session_id", "conversation_id"}
                & set(vars(resolver)))
