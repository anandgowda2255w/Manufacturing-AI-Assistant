"""Shift-wise analytics entry point (the calculation is in analytics/shift_analytics.py).

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from analytics.engine._common import _err, _guard, _resolve_machine, _to_date, get_service


# shift-wise analytics (FactoryDB configured shift windows; see analytics/shift_analytics.py)
@_guard
def get_shift_analytics(machine_id=None, start_date=None, end_date=None, metric="oee", user_id=None, scope=None):
    """Per configured shift: OEE / availability / performance / quality, downtime, rejections or production of
    one machine over a period, with every shift occurrence's coverage state. Highest/lowest shifts are decided by
    the caller from ``data["shifts"]`` only when ``data["comparable"]`` is true.

    ``scope="plant"`` with no machine: every machine the user is authorized for, combined per shift
    (shift_analytics.calculate_plant)."""
    from analytics import shift_analytics
    if not machine_id and str(scope or "").lower() == "plant":
        metric = (metric or "oee").strip().lower()
        metric = {"rejections": "rejection", "rejected": "rejection", "output": "production"}.get(metric, metric)
        if metric not in shift_analytics.SUPPORTED_METRICS:
            return _err(f"Shift-wise {metric} is not supported. Supported: "
                        + ", ".join(shift_analytics.SUPPORTED_METRICS) + ".", state="INVALID_INPUT",
                        reason_code="UNSUPPORTED_SHIFT_METRIC")
        s, e = _to_date(start_date), _to_date(end_date)
        if s is None or e is None or e < s:
            return _err("A valid start and end date are required.", state="INVALID_INPUT", reason_code="INVALID_PERIOD")
        svc = get_service()
        ids = sorted(m.machine_id for m in svc.repo.list_machines())
        if user_id:
            from backend.authorization import get_authorized_machine_ids
            allowed = get_authorized_machine_ids(user_id)
            ids = [i for i in ids if i in allowed]
        return shift_analytics.calculate_plant(svc, ids, s, e, metric, user_id=user_id)
    metric = (metric or "oee").strip().lower()
    metric = {"rejections": "rejection", "rejected": "rejection", "output": "production"}.get(metric, metric)
    if metric not in shift_analytics.SUPPORTED_METRICS:
        return _err(f"Shift-wise {metric} is not supported. Supported: "
                    + ", ".join(shift_analytics.SUPPORTED_METRICS) + ".", state="INVALID_INPUT",
                    reason_code="UNSUPPORTED_SHIFT_METRIC")
    s, e = _to_date(start_date), _to_date(end_date)
    if s is None or e is None or e < s:
        return _err("A valid start and end date are required.", state="INVALID_INPUT", reason_code="INVALID_PERIOD")
    if metric == "production":
        from factory_data.production_screen import calculate
        return shift_analytics.from_production_screen(calculate(user_id, [machine_id], start_date, end_date))
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    if user_id:
        from backend.authorization import get_authorized_machine_ids
        if mid not in get_authorized_machine_ids(user_id):
            return _err("You are not authorized to access one or more requested machines.",
                        state="UNAUTHORIZED", reason_code="MACHINE_ACCESS_DENIED")
    snapshot = getattr(svc.repo, "snapshot", None)
    if snapshot is None:
        return shift_analytics.calculate(svc, mid, s, e, metric)
    with snapshot():
        return shift_analytics.calculate(svc, mid, s, e, metric)
