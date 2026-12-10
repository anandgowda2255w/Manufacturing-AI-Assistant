"""Direct FactoryDB PostgreSQL identity and legacy credential verification."""
from __future__ import annotations

import base64
import hmac
import os

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives.ciphers import Cipher, modes
from cryptography.hazmat.primitives.padding import PKCS7

from backend.database import get_connection

ROLE_BY_FACTORY_TYPE = {1: "admin", 2: "manager", 3: "operator"}

# Environment variable holding FactoryDB's password key.
PASSWORD_KEY_ENV = "MFGAI_FACTORY_PASSWORD_KEY"
_TRIPLEDES_KEY_LENGTHS = (16, 24)


class AuthenticationProviderUnavailable(RuntimeError):
    """FactoryDB PostgreSQL identity lookup or credential verification failed."""


class PasswordKeyNotConfigured(AuthenticationProviderUnavailable):
    """The FactoryDB password key is missing or has an invalid length; login fails closed."""


def _password_key() -> bytes:
    """Read the FactoryDB password key from the environment on every call (never from source code)."""
    raw = os.environ.get(PASSWORD_KEY_ENV, "")
    key = raw.encode("utf-8")
    if len(key) not in _TRIPLEDES_KEY_LENGTHS:
        raise PasswordKeyNotConfigured(
            f"{PASSWORD_KEY_ENV} must be set to the FactoryDB password key (16 or 24 bytes)."
        )
    # A 16-byte key is two-key 3DES (K1,K2,K1), as in .NET; expand it to the identical 24-byte form.
    return key + key[:8] if len(key) == 16 else key


def _decrypt_factory_data_password(encoded: str, key: bytes) -> str:
    """Read the stored credential so the sign-in can be checked."""
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Missing encoded credential")
    ciphertext = base64.b64decode(encoded, validate=True)
    if not ciphertext or len(ciphertext) % 8:
        raise ValueError("Invalid FactoryDB credential length")
    decryptor = Cipher(TripleDES(key), modes.ECB()).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = PKCS7(64).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    return plaintext.decode("utf-8")


def _row_to_user(row):
    if not row:
        return None
    user_id, fullname, user_type = row[:3]
    try:
        user_type = int(user_type)
    except (TypeError, ValueError):
        return None
    role = ROLE_BY_FACTORY_TYPE.get(user_type, "unassigned")
    # The supplied schema has no account-active field. Unknown user types are
    # denied authenticated application access rather than treated as active.
    return {"user_id": user_id, "username": user_id, "fullname": fullname,
            "role": role, "factory_data_user_type": user_type, "active": role != "unassigned"}


def _read_user(sql, params):
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        return _row_to_user(row)
    finally:
        if conn is not None:
            conn.close()


def authenticate_user(username: str, password: str):
    """Verify a FactoryDB password1 value directly against FactoryDB PostgreSQL."""
    username = (username or "").strip()
    if not username or not password:
        return None
    key = _password_key()  # fail closed before touching the database when unconfigured
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT userid, fullname, usertype, password1 "
                "FROM public.usermanager WHERE LOWER(userid)=LOWER(%s)",
                (username,),
            )
            row = cur.fetchone()
    except Exception:
        raise AuthenticationProviderUnavailable(
            "FactoryDB PostgreSQL authentication is temporarily unavailable."
        ) from None
    finally:
        if conn is not None:
            conn.close()
    if not row:
        return None
    try:
        stored_password = _decrypt_factory_data_password(row[3], key)
    except (ValueError, TypeError, UnicodeError):
        # Malformed/unsupported stored data is not a valid credential.
        return None
    if not hmac.compare_digest(stored_password.encode("utf-8"), password.encode("utf-8")):
        return None
    user = _row_to_user(row)
    return user if user and user["active"] else None


def get_user_by_id(user_id):
    if user_id is None:
        return None
    return _read_user("SELECT userid, fullname, usertype FROM public.usermanager WHERE LOWER(userid)=LOWER(%s)",
                      (str(user_id),))


def get_user_by_username(username):
    if not username:
        return None
    return _read_user("SELECT userid, fullname, usertype FROM public.usermanager WHERE LOWER(userid)=LOWER(%s)",
                      (str(username).strip(),))


def list_users():
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT userid, fullname, usertype FROM public.usermanager ORDER BY LOWER(userid)")
            rows = cur.fetchall()
        return [_row_to_user(row) for row in rows]
    finally:
        if conn is not None:
            conn.close()
