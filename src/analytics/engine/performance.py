"""The machine performance investigation (where time and output were lost).

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from factory_data.results import Result
from analytics.engine._common import _err, _from_result, _guard, _period, _resolve_machine, get_service


@_guard
def investigate_machine_performance(machine_id, start_date, end_date):
    """Evidence-based breakdown of where time and output were lost (see analytics/investigation.py)."""
    from analytics.investigation import investigate
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    return investigate(svc, mid, w, start_date, end_date)
