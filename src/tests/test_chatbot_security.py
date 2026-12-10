"""Chatbot machine authorization (U-12): explicit denial, scoping of plant-wide tools, revocation, fail-closed
behaviour and audit. The authorization decisions are deterministic code (never the LLM)."""
from unittest.mock import patch

import pytest

from tests.support.test_identities import revoke_user_machine
from llm import assistant
from llm.assistant import (_PLANT_SCOPED_FUNCTIONS, _apply_ranking_authorization_scope,
                           _validate_machine_authorization, process_query, process_query_for_user)
from factory_data.errors import SourceUnreachable
from tests.support.rest_helpers import audit_rows, make_user

ALL = [f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")]


def chatbot_rows(**kw):
    return [r for r in audit_rows(channel="chatbot", **kw)]


# ------------------------------------------------------------------ fail-closed default
def test_the_internal_pipeline_is_denied_without_a_user_unless_explicitly_enabled(monkeypatch):
    monkeypatch.delenv("MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE")
    before = len(chatbot_rows(outcome="denied"))
    result = process_query("What is the OEE of _FACTORY00001D01M13 last week?")
    assert result.get("error") is True and "Access denied" in result["reply"]
    new = chatbot_rows(outcome="denied")[before:]
    assert new and __import__("json").loads(new[-1][8])["reason"] == "no_authenticated_user"


def test_process_query_for_user_without_a_user_is_denied():
    assert process_query_for_user("OEE of _FACTORY00001D01M13", None).get("error") is True


# ------------------------------------------------------------------ explicit denial + audit
def test_an_unauthorized_machine_is_denied_explicitly_and_audited():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    msg = _validate_machine_authorization("calculate_oee", {"machine_id": "_FACTORY00001D01M16"}, u["user_id"])
    assert msg == "You are not authorized to access machine _FACTORY00001D01M16."
    row = [r for r in chatbot_rows(machine_id="_FACTORY00001D01M16", outcome="denied")][-1]
    assert row[4] == f"user:{u['user_id']} ({u['username']})" and row[2] == "machine_access" and row[7]
    d = __import__("json").loads(row[8])
    assert d["reason"] == "not_authorized" and d["function"] == "calculate_oee"
    assert _validate_machine_authorization("calculate_oee", {"machine_id": "_FACTORY00001D01M13"}, u["user_id"]) is None


def test_every_machine_named_in_a_comparison_must_be_authorized():
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    assert _validate_machine_authorization("compare_machine_analytics", {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]}, u["user_id"]) is None
    msg = _validate_machine_authorization("compare_machine_analytics", {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M27"]}, u["user_id"])
    assert msg == "You are not authorized to access machine _FACTORY00001D01M27."


def test_a_revoked_permission_takes_effect_on_the_next_chatbot_request():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    assert _validate_machine_authorization("calculate_oee", {"machine_id": "_FACTORY00001D01M13"}, u["user_id"]) is None
    revoke_user_machine(u["user_id"], "_FACTORY00001D01M13")
    assert "not authorized" in _validate_machine_authorization("calculate_oee", {"machine_id": "_FACTORY00001D01M13"}, u["user_id"])


# ------------------------------------------------------------------ plant-wide tools are scoped
@pytest.mark.parametrize("fn", sorted(_PLANT_SCOPED_FUNCTIONS))
def test_plant_wide_tools_are_limited_to_the_users_machines(fn):
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M18"])
    args = _apply_ranking_authorization_scope(fn, {"start_date": "2026-04-01", "end_date": "2026-04-02"}, u["user_id"])
    assert args["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M18"]
    none = _apply_ranking_authorization_scope(fn, {"start_date": "a", "end_date": "b"}, make_user("operator")["user_id"])
    assert none["machine_ids"] == []
    admin_user = make_user("admin", ALL)
    admin = _apply_ranking_authorization_scope(fn, {"start_date": "a", "end_date": "b"}, admin_user["user_id"])
    assert admin["machine_ids"] == ALL


def test_a_scope_supplied_by_the_model_is_intersected_never_widened():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    args = _apply_ranking_authorization_scope("get_oee_analytics", {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M41"]}, u["user_id"])
    assert args["machine_ids"] == ["_FACTORY00001D01M13"]


def test_the_scope_reaches_the_backend_call_and_the_allowed_decision_is_audited():
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    captured = {}

    def fake_execute(name, tool_args, user_id=None):
        captured.update(name=name, args=tool_args, user_id=user_id)
        return {"status": "success", "data": {"oee": 1}, "message": ""}

    with patch("llm.assistant.execute_tool", side_effect=fake_execute), \
         patch("llm.assistant.ask_llm", return_value="Plant OEE summary."):
        assistant._execute_and_respond("get_oee_analytics", {"start_date": "2026-04-01", "end_date": "2026-04-02"},
                                       "plant oee", user_id=u["user_id"])
    assert captured["name"] == "get_oee_analytics" and captured["args"]["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]
    assert captured["user_id"] == u["user_id"]                               # the signed-in user reaches the call
    rows = [r for r in chatbot_rows(outcome="allowed") if f"user:{u['user_id']} " in r[4]]
    assert {r[5] for r in rows} == {"_FACTORY00001D01M13", "_FACTORY00001D01M16"}                          # one event per machine in the scope
    assert all(__import__("json").loads(r[8]).get("function") == "get_oee_analytics" for r in rows)


def test_unauthenticated_callers_are_never_scoped_open_when_the_pipeline_is_enabled_only_for_tests():
    # With the test-only opt-in, internal callers are untouched (documented); the default is fail-closed (above).
    args = _apply_ranking_authorization_scope("get_oee_analytics", {"start_date": "a"}, None)
    assert "machine_ids" not in args


# ------------------------------------------------------------------ fail-closed on errors
def test_an_authorization_error_denies_instead_of_crashing_or_allowing(monkeypatch):
    u = make_user("operator", ["_FACTORY00001D01M13"])

    def boom(*a, **k):
        raise RuntimeError("authorization store unavailable")
    monkeypatch.setattr("backend.authorization.is_machine_authorized", boom)
    assert "not authorized" in _validate_machine_authorization("calculate_oee", {"machine_id": "_FACTORY00001D01M13"}, u["user_id"])
    monkeypatch.setattr("backend.authorization.get_authorized_machine_ids", boom)
    assert _apply_ranking_authorization_scope("get_oee_analytics", {}, u["user_id"])["machine_ids"] == []


def test_a_factory_data_outage_for_an_admin_is_a_controlled_reply_not_an_authorization_result(monkeypatch):
    admin = make_user("admin", ALL)
    def unavailable(*args, **kwargs):
        raise SourceUnreachable()
    monkeypatch.setattr(assistant, "_process_query_impl", unavailable)
    r = process_query_for_user("What is the OEE of _FACTORY00001D01M13 for 2026-04-01 to 2026-04-02?", admin["user_id"])
    assert r.get("error") is True and "manufacturing database is unavailable" in r["reply"] and "not authorized" not in r["reply"] and "FactoryDB" not in r["reply"]
