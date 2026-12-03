"""Login throttling/lockout and audit contract (backend.login_guard)."""
import pytest

from backend import auth, login_guard
from backend.login_guard import LoginLocked, LoginThrottle


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(login_guard, "throttle", LoginThrottle(3, 900, 600, clock=c))
    return c


@pytest.fixture
def creds(monkeypatch):
    calls = []

    def fake(username, password):
        calls.append(username)
        return {"user_id": "op1", "username": "op1", "role": "operator"} if (username, password) == ("op1", "good") else None

    monkeypatch.setattr(auth, "authenticate_user", fake)
    return calls


def test_lockout_after_max_failures_and_password_not_checked_while_locked(clock, creds):
    for _ in range(3):
        assert login_guard.login("op1", "bad", channel="web") is None
    before = len(creds)
    with pytest.raises(LoginLocked) as exc:
        login_guard.login("op1", "good", channel="web")
    assert len(creds) == before            # correct password is not even tried while locked
    assert 0 < exc.value.retry_after <= 601


def test_lock_expires(clock, creds):
    for _ in range(3):
        login_guard.login("op1", "bad", channel="web")
    clock.t += 601
    assert login_guard.login("op1", "good", channel="web")["user_id"] == "op1"


def test_user_id_is_case_insensitive_for_throttling(clock, creds):
    for name in ("OP1", "op1", " Op1 "):
        login_guard.login(name, "bad", channel="web")
    with pytest.raises(LoginLocked):
        login_guard.login("op1", "good", channel="web")


def test_success_clears_failure_history(clock, creds):
    login_guard.login("op1", "bad", channel="web")
    login_guard.login("op1", "bad", channel="web")
    assert login_guard.login("op1", "good", channel="web")
    login_guard.login("op1", "bad", channel="web")
    login_guard.login("op1", "bad", channel="web")
    assert login_guard.login("op1", "good", channel="web")


def test_failures_outside_window_do_not_count(clock, creds):
    login_guard.login("op1", "bad", channel="web")
    login_guard.login("op1", "bad", channel="web")
    clock.t += 901
    login_guard.login("op1", "bad", channel="web")
    assert login_guard.login("op1", "good", channel="web")


def test_one_client_spraying_user_ids_is_locked(clock, creds):
    for name in ("a", "b", "c"):
        login_guard.login(name, "bad", channel="rest", client="10.0.0.9")
    with pytest.raises(LoginLocked):
        login_guard.login("op1", "good", channel="rest", client="10.0.0.9")
    assert login_guard.login("op1", "good", channel="rest", client="10.0.0.10")


def test_unknown_and_wrong_password_are_indistinguishable_and_locked_alike(clock, monkeypatch):
    monkeypatch.setattr(auth, "authenticate_user", lambda u, p: None)
    for _ in range(3):
        assert login_guard.login("ghost", "x", channel="web") is None
    with pytest.raises(LoginLocked):
        login_guard.login("ghost", "x", channel="web")


def test_provider_unavailable_does_not_count_as_a_failure(clock, monkeypatch):
    def down(u, p):
        raise auth.AuthenticationProviderUnavailable("down")
    monkeypatch.setattr(auth, "authenticate_user", down)
    for _ in range(5):
        with pytest.raises(auth.AuthenticationProviderUnavailable):
            login_guard.login("op1", "bad", channel="web")
    login_guard.throttle.check("user:op1")  # not locked


def test_login_events_are_audited_without_passwords(clock, creds):
    from tests.support import test_identities
    test_identities.reset_audit()
    login_guard.login("op1", "bad-secret-value", channel="web")
    login_guard.login("op1", "good", channel="web")
    text = repr(test_identities.AUDIT_SINK.events)
    assert "bad-secret-value" not in text and "invalid_login" in text and "allowed" in text


def test_rest_token_endpoint_returns_429_with_retry_after(clock, creds):
    from fastapi.testclient import TestClient
    import main
    client = TestClient(main.app)
    for _ in range(3):
        assert client.post("/auth/token", json={"username": "op1", "password": "bad"}).status_code == 401
    r = client.post("/auth/token", json={"username": "op1", "password": "good"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0


def test_rest_token_endpoint_returns_503_when_password_key_missing(monkeypatch):
    from fastapi.testclient import TestClient
    import main
    monkeypatch.delenv(auth.PASSWORD_KEY_ENV, raising=False)
    r = TestClient(main.app).post("/auth/token", json={"username": "op1", "password": "x"})
    assert r.status_code == 503
