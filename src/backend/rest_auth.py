"""FastAPI integration of backend/security.py: request authentication, machine authorization and safe errors."""
from __future__ import annotations

import logging
import uuid
from typing import List, Optional

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from backend import security
from backend.manufacturing_source import get_service
from factory_data.errors import FactoryDataSourceError

_log = logging.getLogger("mfgai.rest")
_bearer = HTTPBearer(auto_error=False)
_api_key = APIKeyHeader(name="X-API-Key", auto_error=False)


def _correlation_id(request: Request) -> str:
    supplied = request.headers.get("X-Correlation-ID", "")
    cid = supplied if security._CORRELATION_RE.match(supplied or "") else uuid.uuid4().hex
    request.state.correlation_id = cid
    return cid


def require_principal(request: Request,
                      creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
                      api_key: Optional[str] = Depends(_api_key)) -> security.Principal:
    """Authenticate the caller (user token OR service key). Fails closed: anything else is 401/503."""
    cid = _correlation_id(request)

    def deny(reason: str, status: int = 401, detail: str = "Authentication required or invalid."):
        security.audit_access("unknown", None, "denied", "rest", kind="authentication", reason=reason,
                              correlation_id=cid, path=request.url.path)
        raise HTTPException(status_code=status, detail=detail)

    try:
        if creds is not None and (creds.scheme or "").lower() == "bearer":
            try:
                uid = security.verify_user_token(creds.credentials)
            except security.TokenConfigurationError:
                deny("user_tokens_not_configured", 503, "User authentication is not configured.")
            principal = security.principal_for_user_id(uid) if uid is not None else None
            if principal is None:
                deny("invalid_or_expired_token")
        elif api_key:
            principal = security.authenticate_service_key(api_key)
            if principal is None:
                deny("invalid_service_key")
        else:
            deny("no_credentials")
    except HTTPException:
        raise
    except Exception:
        _log.exception("authentication failed unexpectedly")
        deny("authentication_error", 503, "Authentication is temporarily unavailable.")
    return security.Principal(principal.kind, principal.id, principal.name, principal.role, cid)


def authorize_machine(principal: security.Principal, machine_id: str, channel: str = "rest") -> str:
    """Return the canonical FactoryDB machine id or raise the SAME 404 for unknown and unauthorized machines."""
    mid = str(machine_id or "").strip()
    try:
        catalogue = get_service().repo.list_machines()
    except FactoryDataSourceError as exc:
        raise HTTPException(status_code=503, detail=exc.message) from None
    canonical = next((m.machine_id for m in catalogue if m.machine_id.lower() == mid.lower()), None)
    if canonical is None:
        security.audit_access(principal.actor, mid[:64], "denied", channel, reason="unknown_machine",
                              correlation_id=principal.correlation_id)
        raise HTTPException(status_code=404, detail=security.NOT_FOUND_DETAIL)
    if not security.is_allowed(principal, canonical):
        security.audit_access(principal.actor, canonical, "denied", channel, reason="not_authorized",
                              correlation_id=principal.correlation_id)
        raise HTTPException(status_code=404, detail=security.NOT_FOUND_DETAIL)
    security.audit_access(principal.actor, canonical, "allowed", channel, correlation_id=principal.correlation_id)
    return canonical


def plant_scope(principal: security.Principal, channel: str = "rest") -> Optional[List[str]]:
    """Machines a plant-level answer may cover: None = all (admin); otherwise the explicit grants.
    An empty scope is a uniform 404 so nothing reveals what exists."""
    scope = security.authorized_machine_ids(principal)
    if scope is not None and not scope:
        security.audit_access(principal.actor, None, "denied", channel, reason="no_authorized_machines",
                              correlation_id=principal.correlation_id)
        raise HTTPException(status_code=404, detail="No data found")
    security.audit_access(principal.actor, None, "allowed", channel, reason="plant_scope",
                          correlation_id=principal.correlation_id,
                          scope="all" if scope is None else f"{len(scope)} machine(s)")
    return scope


def internal_error(prefix: str, exc: BaseException, principal: Optional[security.Principal] = None) -> HTTPException:
    """A safe HTTP error: data-source failures give their sanitised message (503); anything else a generic message with
    a reference id. The exception text and stack trace go to the server log only."""
    cid = principal.correlation_id if principal else uuid.uuid4().hex
    if isinstance(exc, FactoryDataSourceError):
        return HTTPException(status_code=503, detail=f"{prefix}: {exc.message}")
    _log.error("%s [ref %s]: %s", prefix, cid, type(exc).__name__, exc_info=exc)
    return HTTPException(status_code=500, detail=f"{prefix}. Reference: {cid}")
