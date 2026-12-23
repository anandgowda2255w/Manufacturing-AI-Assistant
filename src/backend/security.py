"""Signed tokens keyed by FactoryDB userid and request identity helpers."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
import psycopg2
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from factory_data import audit

from backend.database import get_connection

_log = logging.getLogger("mfgai.security")
MIN_SECRET_LENGTH = 32
DEFAULT_TOKEN_TTL_SECONDS = 900
_TOKEN_PROCESS_ID = uuid.uuid4().hex
_CORRELATION_RE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
NOT_FOUND_DETAIL = "Machine not found"          # identical for "does not exist" and "not authorized"

correlation_id_var: ContextVar[str] = ContextVar("mfgai_correlation_id", default="")


# principals
@dataclass(frozen=True)
class Principal:
    kind: str                # "user" | "service"
    id: object
    name: str
    role: str                # users: their role; services: "service"
    correlation_id: str = field(default="", compare=False)

    @property
    def actor(self) -> str:
        return f"{self.kind}:{self.id} ({self.name})"

    @property
    def is_admin(self) -> bool:
        return self.kind == "user" and self.role == "admin"


# optional service-account storage in the same factory database
# Optional service-account schema is provisioned explicitly; no FactoryDB users
# or permissions are duplicated in MFGAI tables.


# audit helpers
DEFAULT_AUDIT_DIR = Path(__file__).resolve().parents[2] / "audit"


def install_audit_sinks() -> None:
    """Save who signed in and which machines they asked about. Questions and answers are not recorded.

    ``MFGAI_AUDIT_DIR`` sets the folder; ``off`` disables the trail, with a warning."""
    folder = os.environ.get("MFGAI_AUDIT_DIR", "").strip()
    if folder.casefold() == "off":
        _log.warning("The audit trail is switched off (MFGAI_AUDIT_DIR=off): sign-ins and access are not recorded.")
        audit.set_sinks()
        return
    audit.set_sinks(audit.FileAuditSink(folder or DEFAULT_AUDIT_DIR))


install_audit_sinks()


def current_correlation_id() -> str:
    return correlation_id_var.get() or uuid.uuid4().hex


def audit_access(actor: str, machine_id: Optional[str], outcome: str, channel: str, *, kind: str = "machine_access",
                 reason: Optional[str] = None, correlation_id: Optional[str] = None, **extra) -> None:
    audit.record(kind, outcome, actor, correlation_id or current_correlation_id(), machine_id=machine_id,
                 channel=channel, reason=reason, **extra)


def user_actor(user_id) -> str:
    try:
        from backend.auth import get_user_by_id
        u = get_user_by_id(user_id)
        return f"user:{u['user_id']} ({u['username']})" if u else f"user:{user_id} (unknown)"
    except Exception:
        return f"user:{user_id} (unresolved)"


def audit_chatbot_access(user_id, machine_ids: Iterable[str], outcome: str, *, reason: Optional[str] = None,
                         function: Optional[str] = None, correlation_id: Optional[str] = None) -> None:
    """Record chatbot allow/deny decisions (one event per machine)."""
    actor = user_actor(user_id) if user_id is not None else "user:none (unauthenticated)"
    cid = correlation_id or uuid.uuid4().hex
    ids = [m for m in machine_ids if m] or [None]
    for mid in ids:
        audit_access(actor, mid, outcome, "chatbot", reason=reason, correlation_id=cid, function=function)


# service accounts
def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_service_account(name: str):
    """Create a service account and return ``(service_id, raw_api_key)``. The key is shown only here."""
    name = (name or "").strip()
    if not name:
        raise ValueError("A service account needs a name.")
    raw = "cosk_" + secrets.token_urlsafe(32)
    conn = get_connection(readonly=False)
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO mfgai_app.service_accounts (name, key_hash, active, created_at) VALUES (%s,%s,TRUE,%s) RETURNING service_id",
                    (name, _hash_key(raw), datetime.now(timezone.utc).isoformat()))
        sid = cur.fetchone()[0]
        conn.commit()
    except psycopg2.IntegrityError:
        conn.rollback()
        raise ValueError("A service account with that name already exists.") from None
    finally:
        conn.close()
    audit_access("admin-tooling", None, "created", "admin", kind="service_account", service_id=sid, name=name)
    return sid, raw


def set_service_account_active(service_id: int, active: bool) -> None:
    conn = get_connection(readonly=False)
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE mfgai_app.service_accounts SET active = %s WHERE service_id = %s",
                        (bool(active), service_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    audit_access("admin-tooling", None, "activated" if active else "deactivated", "admin", kind="service_account",
                 service_id=service_id)


def grant_service_machine(service_id: int, machine_id: str) -> None:
    raise RuntimeError("Service machine scope requires the verified FactoryDB authorization adapter.")


def revoke_service_machine(service_id: int, machine_id: str) -> None:
    raise RuntimeError("Service machine scope is managed by the verified FactoryDB authorization adapter.")


def service_machine_ids(service_id: int) -> List[str]:
    return []


def authenticate_service_key(raw_key: Optional[str]) -> Optional[Principal]:
    if not raw_key:
        return None
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT service_id, name, active FROM mfgai_app.service_accounts WHERE key_hash = %s",
                        (_hash_key(raw_key),))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row or not row[2]:
        return None
    return Principal("service", row[0], row[1], "service")


# user tokens (HMAC-signed, short-lived)
class TokenConfigurationError(RuntimeError):
    """MFGAI_TOKEN_SECRET is missing or too short: user tokens cannot be issued or verified (fail-closed)."""


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _secret() -> bytes:
    s = os.environ.get("MFGAI_TOKEN_SECRET", "")
    if len(s) < MIN_SECRET_LENGTH:
        raise TokenConfigurationError("MFGAI_TOKEN_SECRET is not set or shorter than 32 characters.")
    return s.encode("utf-8")


def token_ttl_seconds() -> int:
    try:
        v = int(os.environ.get("MFGAI_TOKEN_TTL_SECONDS", DEFAULT_TOKEN_TTL_SECONDS))
        return min(v, DEFAULT_TOKEN_TTL_SECONDS) if v > 0 else DEFAULT_TOKEN_TTL_SECONDS
    except ValueError:
        return DEFAULT_TOKEN_TTL_SECONDS


def issue_user_token(user_id, now: Optional[float] = None) -> tuple:
    """Return ``(token, expires_in_seconds)``."""
    now = time.time() if now is None else now
    ttl = token_ttl_seconds()
    payload = _b64(json.dumps({"sub": str(user_id), "iat": int(now), "exp": int(now + ttl),
                               "jti": uuid.uuid4().hex, "sid": _TOKEN_PROCESS_ID},
                              separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}", ttl


def verify_user_token(token: str, now: Optional[float] = None) -> Optional[str]:
    """The user id of a valid, unexpired token, else None. Raises TokenConfigurationError when unconfigured."""
    secret = _secret()
    try:
        payload, sig = token.split(".", 1)
        good = _b64(hmac.new(secret, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(_unb64(payload))
        current = time.time() if now is None else now
        if float(data["exp"]) <= current or float(data["iat"]) > current + 60 or data.get("sid") != _TOKEN_PROCESS_ID:
            return None
        subject = data["sub"]
        return subject if isinstance(subject, str) and subject else None
    except Exception:
        return None


def principal_for_user_id(user_id: str) -> Optional[Principal]:
    from backend.auth import get_user_by_id
    u = get_user_by_id(user_id)
    return Principal("user", u["user_id"], u["username"], u["role"]) if u and u.get("active") else None


# authorization
class AccessDenied(Exception):
    """Raised internally; callers translate it (REST: 404, chatbot: explicit message)."""


def is_allowed(principal: Principal, machine_id: str) -> bool:
    """Per-request, uncached, fail-closed decision for one canonical machine id."""
    try:
        if principal.kind == "user":
            from backend.authorization import is_machine_authorized
            return bool(is_machine_authorized(principal.id, machine_id))
        if principal.kind == "service":
            return machine_id in set(service_machine_ids(principal.id))
        return False
    except Exception:                       # cannot verify -> deny
        _log.warning("authorization check failed; denying")
        return False


def authorized_machine_ids(principal: Principal) -> List[str]:
    """Machines a principal may see in plant-level answers.

    A MFGAI role never bypasses explicit machine assignments; missing or
    failed assignment lookups produce an empty scope.
    """
    try:
        if principal.kind == "user":
            from backend.authorization import get_authorized_machine_ids
            return sorted(get_authorized_machine_ids(principal.id))
        return []
    except Exception:
        _log.warning("authorization scope lookup failed; denying")
        return []

