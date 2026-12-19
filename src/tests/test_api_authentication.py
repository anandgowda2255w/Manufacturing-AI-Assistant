"""REST authentication, machine-level authorization, revocation, fail-closed behaviour, audit trail (requirement U-12).

Machine data here is the SYNTHETIC FactoryDB service; the point is WHO may see WHAT. Identity is always derived from a
verified token or service key - never from a client-supplied user id.
"""
import re
import time

import pytest
from fastapi.testclient import TestClient

import main
from backend import security
from backend.authorization import revoke_machine_access
from tests.support.rest_helpers import (PASSWORD, audit_rows, make_service, make_user, unique, user_headers)

client = TestClient(main.app)
P = {"start_date": "2026-04-01", "end_date": "2026-04-02"}
MACHINE_ID = re.compile(r'"machine_id":\s*"(_FACTORY00001D01M\d{2})"')


class _FakeConnection:
    """Records SQL; answers fetchone() through ``answer(sql, params)``. Never reaches a database."""

    def __init__(self, answer=None):
        self.answer, self.executed, self.committed, self._last = answer, [], False, None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self._last = self.answer(sql, params) if self.answer else None

    def fetchone(self):
        return self._last

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def _factory_data_encrypt(plain):
    """Encode a test credential: the inverse of auth._decrypt_factory_data_password."""
    from tests.support import factory_data_password
    return factory_data_password.encode(plain)


def machine_ids_in(response):
    return set(MACHINE_ID.findall(response.text))


def oee(machine_id, headers):
    return client.get("/oee", params={"machine_id": machine_id, **P}, headers=headers)


# ------------------------------------------------------------------ authentication
@pytest.mark.parametrize("path", ["/", "/oee", "/production-summary/plant", "/compare", "/downtime/machine"])
def test_no_credentials_is_401_on_every_route(path):
    assert client.get(path, params={"machine_id": "_FACTORY00001D01M13", "machine1": "_FACTORY00001D01M13", "machine2": "_FACTORY00001D01M16", **P}).status_code == 401


def test_invalid_credentials_are_rejected_and_audited():
    bad = [{"X-API-Key": "cosk_not-a-real-key"}, {"Authorization": "Bearer garbage"},
           {"Authorization": "Bearer abc.def"}, {"Authorization": "Basic Zm9vOmJhcg=="}]
    for h in bad:
        assert client.get("/", headers=h).status_code == 401
    rows = audit_rows(kind="authentication", outcome="denied")
    assert {r[8] and __import__("json").loads(r[8]).get("reason") for r in rows} >= {"invalid_service_key", "invalid_or_expired_token", "no_credentials"}


def test_tampered_and_expired_tokens_are_rejected():
    u = make_user("admin")
    good, _ = security.issue_user_token(u["user_id"])
    payload, sig = good.split(".")
    assert client.get("/", headers={"Authorization": f"Bearer {payload}.{sig[:-2]}AA"}).status_code == 401
    forged_payload = security._b64(b'{"sub":1,"iat":1,"exp":99999999999,"jti":"x"}')
    assert client.get("/", headers={"Authorization": f"Bearer {forged_payload}.{sig}"}).status_code == 401
    old = user_headers(u, now=time.time() - 7200)                      # issued 2 h ago, 1 h lifetime
    assert client.get("/", headers=old).status_code == 401
    assert client.get("/", headers=user_headers(u)).status_code == 200


def test_a_token_for_a_deleted_user_stops_working_on_the_next_request():
    # FactoryDB owns the users (public.usermanager); the identity is re-read on every request, so a user removed
    # in FactoryDB loses access with the SAME token. The test double models the FactoryDB row being deleted.
    from tests.support import test_identities
    u = make_user("operator", ["_FACTORY00001D01M13"])
    h = user_headers(u)
    assert oee("_FACTORY00001D01M13", h).status_code == 200
    test_identities.USERS.pop(u["user_id"].casefold())
    assert oee("_FACTORY00001D01M13", h).status_code == 401


def test_the_legacy_shared_api_key_variable_grants_nothing(monkeypatch):
    monkeypatch.setenv("API_KEY", "legacy-shared-key")
    assert client.get("/", headers={"X-API-Key": "legacy-shared-key"}).status_code == 401
    assert oee("_FACTORY00001D01M13", {"X-API-Key": "legacy-shared-key"}).status_code == 401


def test_login_issues_a_working_token_and_never_says_which_part_was_wrong(monkeypatch):
    # The real authenticate_user() runs: FactoryDB's TripleDES-encrypted password1 is read through a fake read-only
    # connection (no database), decrypted and compared. Unknown user and wrong password look identical.
    from backend import auth
    u = make_user("operator", ["_FACTORY00001D01M13"])
    rows = {u["username"].casefold(): (u["username"], "test double", 3, _factory_data_encrypt(PASSWORD))}
    monkeypatch.setattr(auth, "get_connection", lambda *a, **k: _FakeConnection(
        lambda sql, params: rows.get(str(params[0]).casefold()) if "usermanager" in sql else None))
    r = client.post("/auth/token", json={"username": u["username"], "password": PASSWORD})
    assert r.status_code == 200 and r.json()["token_type"] == "bearer" and r.json()["expires_in"] > 0
    assert oee("_FACTORY00001D01M13", {"Authorization": f"Bearer {r.json()['access_token']}"}).status_code == 200
    wrong_pw = client.post("/auth/token", json={"username": u["username"], "password": "nope"})
    wrong_user = client.post("/auth/token", json={"username": "no_such_user_xyz", "password": "nope"})
    assert r.headers["X-Correlation-ID"]
    assert wrong_pw.headers["X-Correlation-ID"] != r.headers["X-Correlation-ID"]
    assert wrong_pw.status_code == wrong_user.status_code == 401 and wrong_pw.json() == wrong_user.json()


@pytest.mark.parametrize("secret", [None, "short-secret"])
def test_user_tokens_fail_closed_when_the_signing_secret_is_missing_or_weak(monkeypatch, secret):
    u = make_user("admin")
    token, _ = security.issue_user_token(u["user_id"])               # issued while configured
    if secret is None:
        monkeypatch.delenv("MFGAI_TOKEN_SECRET")
    else:
        monkeypatch.setenv("MFGAI_TOKEN_SECRET", secret)
    assert client.post("/auth/token", json={"username": u["username"], "password": PASSWORD}).status_code == 503
    assert client.get("/", headers={"Authorization": f"Bearer {token}"}).status_code == 503


# ------------------------------------------------------------------ user authorization
def test_a_user_reaches_only_their_machines_and_denial_looks_like_non_existence():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    h = user_headers(u)
    ok = oee("_FACTORY00001D01M13", h)
    assert ok.status_code == 200 and ok.headers["X-Correlation-ID"]
    denied = oee("_FACTORY00001D01M16", h)                       # exists, but not granted
    unknown = oee("ZZZ-404", h)                   # does not exist
    assert denied.status_code == unknown.status_code == 404
    assert denied.json() == unknown.json() == {"detail": security.NOT_FOUND_DETAIL}
    assert "_FACTORY00001D01M16" not in denied.text and "authoriz" not in denied.text.lower()


def test_no_manufacturing_data_is_returned_after_a_denial():
    h = user_headers(make_user("operator", ["_FACTORY00001D01M13"]))
    for path, extra in (("/oee", {}), ("/downtime/machine", {}), ("/rejection/machine", {}),
                        ("/production-summary/machine", {})):
        r = client.get(path, params={"machine_id": "_FACTORY00001D01M21", **P, **extra}, headers=h)
        assert r.status_code == 404 and "oee" not in r.text.lower().replace("not found", "")


def test_admin_may_access_every_enabled_machine_but_unknown_ones_are_404():
    h = user_headers(make_user("admin"))
    assert oee("_FACTORY00001D01M41", h).status_code == 200 and oee("NOPE", h).status_code == 404


def test_plant_level_answers_cover_only_authorized_machines():
    u = make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M18"])
    r = client.get("/production-summary/plant", params=P, headers=user_headers(u))
    assert r.status_code == 200
    assert machine_ids_in(r) == {"_FACTORY00001D01M13", "_FACTORY00001D01M18"}, r.text
    admin = client.get("/production-summary/plant", params=P, headers=user_headers(make_user("admin")))
    assert len(machine_ids_in(admin)) == 10


def test_a_user_with_no_grants_gets_nothing_from_plant_level_endpoints():
    h = user_headers(make_user("operator"))
    for path in ("/oee/plant", "/downtime", "/rejection", "/production-summary", "/production-summary/plant"):
        r = client.get(path, params=P, headers=h)
        assert r.status_code == 404 and r.json() == {"detail": "No data found"}, path


def test_comparing_requires_both_machines_to_be_authorized():
    h = user_headers(make_user("operator", ["_FACTORY00001D01M13"]))
    r = client.get("/compare", params={"machine1": "_FACTORY00001D01M13", "machine2": "_FACTORY00001D01M16", **P}, headers=h)
    assert r.status_code == 404 and r.json() == {"detail": security.NOT_FOUND_DETAIL}
    h2 = user_headers(make_user("operator", ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]))
    assert client.get("/compare", params={"machine1": "_FACTORY00001D01M13", "machine2": "_FACTORY00001D01M16", **P}, headers=h2).status_code == 200


def test_a_revoked_machine_permission_applies_to_the_very_next_request():
    # Machine permissions live in FactoryDB (usermanager.operatormachines); MFGAI never edits them and re-reads
    # them on every request, so a revocation made in FactoryDB applies to the very next request.
    from tests.support import test_identities
    u = make_user("operator", ["_FACTORY00001D01M13"])
    h = user_headers(u)                           # the SAME token before and after
    assert oee("_FACTORY00001D01M13", h).status_code == 200
    with pytest.raises(RuntimeError):
        revoke_machine_access("admin", u["user_id"], "_FACTORY00001D01M13")      # MFGAI refuses to own permissions
    test_identities.revoke_user_machine(u["user_id"], "_FACTORY00001D01M13")      # the change made in FactoryDB
    assert oee("_FACTORY00001D01M13", h).status_code == 404
    assert client.get("/oee/plant", params=P, headers=h).status_code == 404


def test_a_client_supplied_user_id_is_never_trusted():
    victim = make_user("operator", ["_FACTORY00001D01M13"])
    attacker = make_user("operator", ["_FACTORY00001D01M16"])
    h = user_headers(attacker)
    r = client.get("/oee", params={"machine_id": "_FACTORY00001D01M13", "UserId": victim["user_id"], "user_id": victim["user_id"], **P},
                   headers={**h, "X-User-Id": str(victim["user_id"])})
    assert r.status_code == 404


# ------------------------------------------------------------------ service-to-service access
def test_a_service_key_is_not_a_master_key():
    svc = make_service()                          # valid key, no machine grants
    assert client.get("/", headers=svc["headers"]).status_code == 200            # authenticated ...
    assert oee("_FACTORY00001D01M13", svc["headers"]).status_code == 404                        # ... but sees nothing
    assert client.get("/production-summary/plant", params=P, headers=svc["headers"]).status_code == 404


def test_a_service_account_has_no_machine_scope_under_the_verified_policy():
    # The verified policy has no FactoryDB source for service-account machine scope, so MFGAI grants none:
    # assigning machines is refused and an authenticated service key still sees no manufacturing data.
    with pytest.raises(ValueError):
        make_service(["_FACTORY00001D01M16"])
    with pytest.raises(RuntimeError):
        security.grant_service_machine(1, "_FACTORY00001D01M16")
    assert security.service_machine_ids(1) == []
    svc = make_service()
    assert client.get("/", headers=svc["headers"]).status_code == 200
    assert oee("_FACTORY00001D01M16", svc["headers"]).status_code == 404
    assert client.get("/production-summary/plant", params=P, headers=svc["headers"]).status_code == 404


def test_deactivating_a_service_account_applies_to_the_next_request(monkeypatch):
    from tests.support import test_identities
    svc = make_service()
    assert client.get("/", headers=svc["headers"]).status_code == 200
    # The real set_service_account_active() issues the UPDATE (captured by a fake writable connection) ...
    conn = _FakeConnection()
    monkeypatch.setattr(security, "get_connection", lambda *a, **k: conn)
    security.set_service_account_active(svc["service_id"], False)
    assert any("UPDATE mfgai_app.service_accounts SET active" in sql and params == (False, svc["service_id"])
               for sql, params in conn.executed) and conn.committed
    # ... and the stored flag is read on the next request.
    test_identities.SERVICES[svc["key"]]["active"] = False
    assert client.get("/", headers=svc["headers"]).status_code == 401


def test_service_keys_are_stored_only_as_hashes(monkeypatch):
    # The real create_service_account() runs against a fake writable connection that records every parameter.
    conn = _FakeConnection(lambda sql, params: (7,) if "INSERT" in sql else None)
    monkeypatch.setattr(security, "get_connection", lambda *a, **k: conn)
    service_id, raw_key = security.create_service_account("hash-check")
    stored = " ".join(str(v) for _, params in conn.executed for v in (params or ()))
    assert service_id == 7 and raw_key.startswith("cosk_")
    assert raw_key not in stored and security._hash_key(raw_key) in stored


# ------------------------------------------------------------------ fail-closed
def test_an_authorization_error_denies_access(monkeypatch):
    u = make_user("operator", ["_FACTORY00001D01M13"])
    h = user_headers(u)
    assert oee("_FACTORY00001D01M13", h).status_code == 200

    def boom(*a, **k):
        raise RuntimeError("authorization store unavailable")
    monkeypatch.setattr("backend.authorization.is_machine_authorized", boom)
    r = oee("_FACTORY00001D01M13", h)
    assert r.status_code == 404 and "unavailable" not in r.text
    monkeypatch.setattr("backend.authorization.get_authorized_machine_ids", boom)
    assert client.get("/oee/plant", params=P, headers=h).status_code == 404


@pytest.mark.real_source
def test_when_factory_data_is_unavailable_a_valid_caller_gets_a_controlled_503():
    h = user_headers(make_user("admin"))
    r = oee("_FACTORY00001D01M13", h)
    assert r.status_code == 503 and "MFGAI_FACTORY_DSN is not set" in r.text


# ------------------------------------------------------------------ audit trail
def test_allowed_and_denied_decisions_are_recorded_with_who_what_when_and_a_correlation_id():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    h = {**user_headers(u), "X-Correlation-ID": "req-audit-0001"}
    r1 = oee("_FACTORY00001D01M13", h)
    r2 = oee("_FACTORY00001D01M16", h)
    assert r1.headers["X-Correlation-ID"] == r2.headers["X-Correlation-ID"] == "req-audit-0001"
    rows = [r for r in audit_rows(correlation_id="req-audit-0001") if r[2] == "machine_access"]
    by = {(r[5], r[3]): r for r in rows}
    assert ("_FACTORY00001D01M13", "allowed") in by and ("_FACTORY00001D01M16", "denied") in by
    for r in rows:
        assert r[4] == f"user:{u['user_id']} ({u['username']})" and r[6] == "rest" and r[1].endswith("+00:00")
    assert __import__("json").loads(by[("_FACTORY00001D01M16", "denied")][8])["reason"] == "not_authorized"


def test_unknown_machine_denials_are_audited_with_their_real_reason():
    h = {**user_headers(make_user("operator", ["_FACTORY00001D01M13"])), "X-Correlation-ID": "req-audit-0002"}
    oee("NO-SUCH-MACHINE", h)
    row = [r for r in audit_rows(correlation_id="req-audit-0002") if r[2] == "machine_access"][0]
    assert row[3] == "denied" and row[5] == "NO-SUCH-MACHINE" and __import__("json").loads(row[8])["reason"] == "unknown_machine"


def test_an_invalid_correlation_id_is_replaced_not_echoed():
    r = client.get("/", headers={**user_headers(make_user("admin")), "X-Correlation-ID": "bad id <script>"})
    assert r.headers["X-Correlation-ID"] != "bad id <script>" and re.fullmatch(r"[0-9a-f]{32}", r.headers["X-Correlation-ID"])


def test_the_audit_trail_never_contains_secrets():
    u = make_user("operator", ["_FACTORY00001D01M13"])
    token, _ = security.issue_user_token(u["user_id"])
    svc = make_service()
    client.post("/auth/token", json={"username": u["username"], "password": PASSWORD})
    client.post("/auth/token", json={"username": u["username"], "password": "wrong-password-xyz"})
    oee("_FACTORY00001D01M13", {"Authorization": f"Bearer {token}"})
    oee("_FACTORY00001D01M16", svc["headers"])
    client.get("/", headers={"X-API-Key": "cosk_leaked-key-value"})
    dump = " ".join(str(c) for r in audit_rows() for c in r)
    for secret in (PASSWORD, "wrong-password-xyz", token, token.split(".")[1], svc["key"], "cosk_leaked-key-value"):
        assert secret not in dump


# ------------------------------------------------------------------ error handling
def test_internal_errors_do_not_expose_sql_credentials_or_stack_traces(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("SELECT secret FROM t WHERE password='hunter2' at /srv/app/x.py line 9")
    monkeypatch.setattr(main, "calculate_oee", boom)
    h = {**user_headers(make_user("admin")), "X-Correlation-ID": "req-error-0001"}
    r = oee("_FACTORY00001D01M13", h)
    assert r.status_code == 500
    assert "hunter2" not in r.text and "SELECT" not in r.text and "/srv/app" not in r.text and "Traceback" not in r.text
    assert "req-error-0001" in r.json()["detail"]
