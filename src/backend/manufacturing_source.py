"""The ONE seam between the chatbot and manufacturing data.

Every manufacturing read goes  analytics_engine -> get_service() -> factory_data.service ->
PostgresRepository -> the existing FactoryDB PostgreSQL database (normally on another machine).

* No fallback: if the database is not configured or not reachable a controlled
  :class:`ManufacturingSourceUnavailable` is raised.
* Credentials come only from the environment (see factory_data/factory.py) and are never logged.
* Application-owned identity and access assignments use a different store - see
  backend/database.py.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional

from factory_data.errors import FactoryDataSourceError
from factory_data.factory import build_service_from_env, live_mode
from factory_data.live_provider import LiveStatusProvider
from factory_data.service import ManufacturingService

_NEGATIVE_CACHE_SECONDS = 5.0


#: The manufacturing data source cannot be used (not configured, unreachable, rejected, timed out, schema
#: mismatch...). This IS the factory data-source error family: ``category`` is a stable code and ``message`` is
#: safe to show to a user (no host, user name, database name or password). Catching it catches every failure,
#: whether it happened while connecting or later in a query.
ManufacturingSourceUnavailable = FactoryDataSourceError


_lock = threading.Lock()
_service: Optional[ManufacturingService] = None
_last_failure = None          # (monotonic time, ManufacturingSourceUnavailable)


def _unavailable(exc: FactoryDataSourceError) -> FactoryDataSourceError:
    return exc


def get_service() -> ManufacturingService:
    """The process-wide FactoryDB service (built lazily from the environment)."""
    global _service, _last_failure
    if _service is not None:
        return _service
    with _lock:
        if _service is not None:
            return _service
        if _last_failure and time.monotonic() - _last_failure[0] < _NEGATIVE_CACHE_SECONDS:
            raise _last_failure[1]
        try:
            _service = build_service_from_env(os.environ)
            _last_failure = None
            return _service
        except FactoryDataSourceError as exc:
            err = _unavailable(exc)
            _last_failure = (time.monotonic(), err)
            raise err from None


def get_live_provider() -> LiveStatusProvider:
    """The configured machine-status provider (database | disabled)."""
    return get_service().live


def source_status() -> dict:
    """Controlled health report for the UI (no secrets)."""
    try:
        svc = get_service()
        svc.repo.list_machines()
        return {"ok": True, "category": "OK", "message": "FactoryDB database reachable.",
                "live_status_mode": live_mode(os.environ)}
    except ManufacturingSourceUnavailable as exc:
        return {"ok": False, "category": exc.category, "message": exc.message,
                "live_status_mode": _safe_mode()}
    except FactoryDataSourceError as exc:
        return {"ok": False, "category": exc.category, "message": exc.public_message,
                "live_status_mode": _safe_mode()}


def _safe_mode() -> str:
    try:
        return live_mode(os.environ)
    except FactoryDataSourceError:
        return "invalid"


# ---- test support -------------------------------------------------------------------------
def set_service_for_testing(service: Optional[ManufacturingService]) -> None:
    global _service, _last_failure
    _service, _last_failure = service, None


def reset_for_testing() -> None:
    set_service_for_testing(None)
