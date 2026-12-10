"""backend/machine_status.py - machine status for the chatbot and dashboard.

Machine status comes from the configured status provider (factory_data/live_provider.py), selected by
MFGAI_LIVE_STATUS:

  database   the FactoryDB dashboard query on machinerealtime, accepted as CURRENT only when fresh.
  disabled   (default) no status source: every status request is answered "not connected".

There is no persisted status table, no default of "Running", no MQTT subscriber, and old history is never
presented as the current state.
"""
from __future__ import annotations

from typing import Dict, Iterable

from backend.manufacturing_source import ManufacturingSourceUnavailable, get_service
from factory_data import machine_status as _ms
from factory_data.results import Result


def get_machine_status(machine_id: str) -> Result:
    """Current status of one machine as a structured Result (never raises for a source outage)."""
    try:
        svc = get_service()
        return _ms.get_current_machine_status(svc.repo, svc.live, machine_id)
    except ManufacturingSourceUnavailable as exc:
        return Result.unavailable(exc.message, reason_code=exc.category, source="factory")


def get_all_machine_statuses(machine_ids: Iterable[str]) -> Dict[str, Result]:
    """{machine_id: Result}. A machine without a status is reported as such, never defaulted."""
    return {mid: get_machine_status(mid) for mid in machine_ids}
