"""Direct PostgreSQL credential verification contract tests."""
import base64
import hashlib
import hmac
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from backend import auth
from tests.support import factory_data_password


def _encoded_password(password):
    return factory_data_password.encode(password)


def _licence_style_aes(password):
    """The AES-CBC licence-file format MFGAI previously (wrongly) used for passwords."""
    key = hashlib.sha256(b"ThisIsMySuperSecureAESKey12345678").digest()
    iv = bytes(range(16))
    padder = PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(password.encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return base64.b64encode(iv + encryptor.update(padded) + encryptor.finalize()).decode()


class _Cursor:
    def __init__(self, row, username):
        self.row = row
        self.username = username
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, sql, params):
        assert "FROM public.usermanager" in sql
        assert "LOWER(userid)=LOWER(%s)" in sql
        assert params == (self.username,)
    def fetchone(self): return self.row


def _db(monkeypatch, row, username):
    conn = Mock()
    conn.cursor.return_value = _Cursor(row, username)
    monkeypatch.setattr(auth, "get_connection", lambda: conn)
    return conn


def test_factory_data_types_map_and_unknown_type_is_denied():
    assert auth.ROLE_BY_FACTORY_TYPE == {1: "admin", 2: "manager", 3: "operator"}
    assert auth._row_to_user(("u", "User", 0))["active"] is False
    assert auth._row_to_user(("u", "User", 99))["active"] is False


def test_valid_credentials_are_verified_against_existing_pg_user(monkeypatch):
    conn = _db(monkeypatch, ("FactoryDB", "FactoryDB Admin", 1, _encoded_password("provided-password")), "FactoryDB")
    user = auth.authenticate_user("FactoryDB", "provided-password")
    assert user["user_id"] == "FactoryDB" and user["role"] == "admin"
    assert conn.close.called


def test_invalid_password_returns_no_identity(monkeypatch):
    _db(monkeypatch, ("Project1", "Operator", 3, _encoded_password("right-password")), "Project1")
    assert auth.authenticate_user("Project1", "wrong-password") is None


def test_malformed_password_value_fails_closed(monkeypatch):
    _db(monkeypatch, ("Project1", "Operator", 3, "not-base64"), "Project1")
    assert auth.authenticate_user("Project1", "anything") is None


def test_no_user_returns_no_identity(monkeypatch):
    _db(monkeypatch, None, "missing")
    assert auth.authenticate_user("missing", "password") is None


def test_password_comparison_uses_constant_time_compare(monkeypatch):
    _db(monkeypatch, ("u", "User", 1, _encoded_password("secret")), "u")
    compare = Mock(wraps=hmac.compare_digest)
    monkeypatch.setattr(auth.hmac, "compare_digest", compare)
    assert auth.authenticate_user("u", "secret")
    compare.assert_called_once()


def test_postgres_authentication_failure_is_sanitized_and_fails_closed(monkeypatch):
    def unavailable():
        raise RuntimeError("dsn must never be exposed")
    monkeypatch.setattr(auth, "get_connection", unavailable)
    try:
        auth.authenticate_user("factory", "provided-password")
    except auth.AuthenticationProviderUnavailable as exc:
        assert "dsn" not in str(exc).lower()
    else:
        raise AssertionError("database failure unexpectedly authenticated")


def test_unknown_factory_data_user_type_cannot_sign_in(monkeypatch):
    _db(monkeypatch, ("u", "Unknown", 0, _encoded_password("secret")), "u")
    assert auth.authenticate_user("u", "secret") is None


def test_short_factory_data_password_encodes_to_16_bytes_like_stored_rows():
    # FactoryDB rows decode to 16 bytes: TripleDES 8-byte blocks fit; AES-CBC (IV + block) needs >= 32.
    assert len(base64.b64decode(_encoded_password("Admin@12345"))) == 16


def test_tripledes_value_round_trips_with_configured_key():
    key = auth._password_key()
    assert auth._decrypt_factory_data_password(_encoded_password("pässwörd-1"), key) == "pässwörd-1"


def test_licence_style_aes_value_is_not_accepted_as_a_password(monkeypatch):
    _db(monkeypatch, ("u", "User", 1, _licence_style_aes("secret")), "u")
    assert auth.authenticate_user("u", "secret") is None


def test_value_encrypted_with_another_key_is_rejected(monkeypatch):
    _db(monkeypatch, ("u", "User", 1, factory_data_password.encode("secret", key="OtherKey16chars!")), "u")
    assert auth.authenticate_user("u", "secret") is None


@pytest.mark.parametrize("value", [None, "", "short", "x" * 17])
def test_missing_or_invalid_password_key_fails_closed_before_db(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(auth.PASSWORD_KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(auth.PASSWORD_KEY_ENV, value)
    monkeypatch.setattr(auth, "get_connection", Mock(side_effect=AssertionError("db must not be touched")))
    with pytest.raises(auth.PasswordKeyNotConfigured):
        auth.authenticate_user("u", "secret")
