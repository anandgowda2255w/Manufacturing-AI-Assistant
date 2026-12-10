"""Part-wise OEE, operator-wise OEE and the machine-recorded Work Order report.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from typing import Any, Dict

from analytics.engine._common import _err, _guard, _resolve_machine, _to_date, get_service


# part-wise / operator-wise OEE and the machine-recorded Work Order report (factory_data/work_order_oee.py)
def _work_order_scope(machine_id, start_date, end_date, user_id):
    """(svc, machine config, start, end) or an error envelope."""
    from analytics.shift_analytics import max_days
    s, e = _to_date(start_date), _to_date(end_date)
    if s is None or e is None or e < s:
        return _err("A valid start and end date are required.", state="INVALID_INPUT", reason_code="INVALID_PERIOD")
    if (e - s).days + 1 > max_days():
        return _err(f"This breakdown is calculated shift by shift from FactoryDB records and is limited to {max_days()} "
                    f"days per request (this request has {(e - s).days + 1}). Please choose a shorter period.",
                    state="UNAVAILABLE", reason_code="RANGE_TOO_LONG", data={"max_days": max_days()})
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
    m = svc.repo.get_machine(mid)
    if m.history_type != 1:
        return _err(f"{m.machine_name} records raw data (history type {m.history_type}); FactoryDB's part, operator "
                    "and work-order reports read the daily views only.", state="UNAVAILABLE",
                    reason_code="UNSUPPORTED_HISTORY_TYPE")
    return svc, m, s, e


def _granularity(value) -> str:
    return "shift" if str(value or "").strip().lower() in ("shift", "shifts", "shift-wise", "shiftwise") else "day"


def _breakdown_envelope(m, s, e, result: Dict[str, Any], what: str, filters: Dict[str, Any]) -> Dict[str, Any]:
    data = {"machine_id": m.machine_id, "machine_name": m.machine_name, "start_date": s.isoformat(),
            "end_date": e.isoformat(), "filters": {k: v for k, v in filters.items() if v}, **result}
    if not result.get("rows"):
        named = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in data["filters"].items())
        return {"status": "no_data", "state": "NO_DATA", "reason_code": "NO_MATCHING_ROWS", "data": data,
                "message": f"FactoryDB has no {what} records for {m.machine_name}"
                           + (f" ({named})" if named else "") + " in this period (missing data, not zero)."}
    return {"status": "success", "state": "SUCCESS", "data": data, "message": "", "warnings": []}


@_guard
def get_part_wise_oee(machine_id, start_date, end_date, granularity="day", product_id=None, work_order_id=None,
                      program=None, user_id=None):
    """FactoryDB part-wise OEE (OEE report, Oee Type 'Part count wise') per production day or per shift: OEE per
    program / product (N1) / work order (N2)."""
    from factory_data.work_order_oee import part_or_operator_oee
    scope = _work_order_scope(machine_id, start_date, end_date, user_id)
    if isinstance(scope, dict):
        return scope
    svc, m, s, e = scope
    filters = {"product_id": product_id, "work_order_id": work_order_id, "program": program}
    try:
        res = part_or_operator_oee(svc.repo, m, s, e, "part", _granularity(granularity), filters, now=svc._now())
    except LookupError as exc:
        return _err(str(exc), state="UNAVAILABLE", reason_code="SOURCE_UNAVAILABLE")
    return _breakdown_envelope(m, s, e, res, "part-wise OEE", filters)


@_guard
def get_operator_wise_oee(machine_id, start_date, end_date, granularity="day", operator_id=None, user_id=None):
    """FactoryDB operator-wise OEE (OEE report, Oee Type 'Operator wise'): one row per shift, operator and program;
    per day, each operator's plain mean (FactoryDB style)."""
    from factory_data.work_order_oee import part_or_operator_oee
    scope = _work_order_scope(machine_id, start_date, end_date, user_id)
    if isinstance(scope, dict):
        return scope
    svc, m, s, e = scope
    filters = {"operator_id": operator_id}
    try:
        res = part_or_operator_oee(svc.repo, m, s, e, "operator", _granularity(granularity), filters, now=svc._now())
    except LookupError as exc:
        return _err(str(exc), state="UNAVAILABLE", reason_code="SOURCE_UNAVAILABLE")
    return _breakdown_envelope(m, s, e, res, "operator-wise OEE", filters)


@_guard
def get_work_order_production(machine_id, start_date, end_date, granularity="day", product_id=None,
                              work_order_id=None, operator_id=None, user_id=None):
    """FactoryDB Work Order report: production per product (N1) / work order (N2) AS RECORDED BY THE MACHINE, per
    production day (or per shift). Not ERP production orders (get_production_order_progress)."""
    from factory_data.work_order_oee import work_order_production
    scope = _work_order_scope(machine_id, start_date, end_date, user_id)
    if isinstance(scope, dict):
        return scope
    svc, m, s, e = scope
    filters = {"product_id": product_id, "work_order_id": work_order_id, "operator_id": operator_id}
    try:
        res = work_order_production(svc.repo, m, s, e, _granularity(granularity), filters, now=svc._now())
    except LookupError as exc:
        return _err(str(exc), state="UNAVAILABLE", reason_code="SOURCE_UNAVAILABLE")
    return _breakdown_envelope(m, s, e, res, "work-order production", filters)
