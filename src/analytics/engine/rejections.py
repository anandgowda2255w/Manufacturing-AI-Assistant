"""Rejections: one machine and plant-wide, with the processed-parts denominator rule.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

import datetime as _dt

from factory_data.results import Result, Status
from factory_data.window import TimeWindow
from analytics.engine._common import (
    _err, _from_result, _guard, _period, _prefetch_fleet, _resolve_machine, _scope, get_service,
)


COUNTER_COVERAGE_COMPLETE = 0.99   # share of the period with counter readings treated as complete for a rate


def _processed_count_denominator(status, data):
    """Return (observed count, state, verified) for a processed-count denominator.

    FactoryDB production results can include a count while explicitly warning that
    the history coverage is shorter than the requested interval. Such a count is
    useful to display as observed data, but it is not a complete denominator for
    a rejection rate.
    """
    status = getattr(status, "value", status)
    data = data if isinstance(data, dict) else {}
    count = data.get("part_count")
    if status != Status.SUCCESS.value or count is None:
        return count, status if status != Status.SUCCESS.value else "COUNT_UNAVAILABLE", False
    coverage = data.get("counter_quality")
    if isinstance(coverage, dict):
        recorded, expected = coverage.get("recorded_seconds"), coverage.get("period_seconds")
        if recorded is None or expected is None:
            return count, "COUNTER_COVERAGE_UNVERIFIED", False
        try:
            # A few missing sample intervals (>= 99% of the period recorded) do not make the count incomplete;
            # real gaps (e.g. half the period unrecorded) still withhold the rate.
            if recorded < expected * COUNTER_COVERAGE_COMPLETE:
                return count, "PARTIAL_COUNTER_COVERAGE", False
        except TypeError:
            return count, "COUNTER_COVERAGE_UNVERIFIED", False
    return count, Status.SUCCESS.value, True


@_guard
def get_machine_rejection(machine_id, start_date, end_date):
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    res = svc.rejections([mid], w)
    if res.status != Status.SUCCESS:
        return _from_result(res)
    # A period that is still running is counted up to now: the hours after now have no counter readings yet, which is
    # not missing coverage. Counter gaps inside the recorded time still withhold the rate.
    prod_w = w
    now = _dt.datetime.now().replace(microsecond=0)
    if w.start < now < w.end:
        prod_w = TimeWindow(w.start, now)
    prod = svc.production([mid], prod_w, by_program=False)
    tp, denominator_status, denominator_verified = _processed_count_denominator(
        prod.status.value, prod.data)
    d = res.data
    rate = None if not denominator_verified else (0.0 if tp == 0 else round(d["total_rejected"] / tp * 100, 2))
    payload = {"machine_id": mid, "start_date": str(start_date), "end_date": str(end_date),
               "total_production": tp, "total_rejection": d["total_rejected"],
               "total_good": None if not denominator_verified else tp - d["total_rejected"],
               "good_rate": None if rate is None else round(100.0 - rate, 2),
               "rejection_rate": rate,
               "production_denominator_status": denominator_status,
               "production_count_complete": denominator_verified,
               "by_reason": d["by_reason"], "unmatched_reason_quantity": d["unmatched_reason_quantity"]}
    response = _from_result(res, payload)
    if denominator_verified and w.end > _dt.datetime.now():
        response.setdefault("warnings", []).append("The period is still running; figures are up to now.")
    if not denominator_verified:
        response["status"] = "error"
        response["state"] = "PARTIAL"
        response["reason_code"] = "REJECTION_DENOMINATOR_UNAVAILABLE"
        response["message"] = ("Rejection entries were read, but processed production could not be verified; "
                                "no rejection rate or good-part total is reported.")
        response.setdefault("warnings", []).append(f"Processed-count source: {denominator_status}.")
    return response


@_guard
def get_rejection_analytics(start_date, end_date, machine_ids=None):
    svc = get_service()
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    scope, err = _scope(svc, machine_ids)
    if err:
        return err
    svc = _prefetch_fleet(svc, scope[0], w)
    res = svc.rejections(scope[0], w, all_machines=scope[1], always_group=True)
    if res.data is None or "machines" not in res.data:
        return _from_result(res)
    prod = svc.production(scope[0], w, all_machines=scope[1], by_program=False, always_group=True)
    pitems = (prod.data or {}).get("machines", {})
    pmap = {}
    pstatus = {}
    for mid, item in pitems.items():
        count, state, verified = _processed_count_denominator(item.get("status"), item.get("data"))
        pstatus[mid] = state
        if verified:
            pmap[mid] = count
    out = []
    missing_denominators = []
    for mid, r in res.data["machines"].items():
        if r["status"] == "SUCCESS":
            rc, pc = r["data"]["total_rejected"], pmap.get(mid)
            denominator_status = pstatus.get(mid, pitems.get(mid, {}).get("status", prod.status.value))
            if pc is None:
                missing_denominators.append(f"{mid} ({denominator_status})")
            observed_count = (pitems.get(mid, {}).get("data") or {}).get("part_count")
            out.append({"machine_id": mid, "rejection_count": rc,
                        "production_count": pc if pc is not None else observed_count,
                        "production_count_complete": pc is not None,
                        "production_denominator_status": denominator_status,
                        "rejection_rate": None if pc is None else
                        (0.0 if pc == 0 else round(rc / pc * 100, 2))})
    if not out:
        return _err("No rejection entries were found for this period.", state=res.status.value,
                    reason_code=res.reason_code or "NO_DATA", data=res.data)
    complete = res.status == Status.SUCCESS and not missing_denominators
    warnings = list(res.warnings)
    message = "" if complete else "Rejection totals are incomplete or at least one processed-count denominator is unavailable."
    if missing_denominators:
        warnings.append("Processed-count denominator unavailable for: " + ", ".join(missing_denominators) +
                        ". Rejection rates are withheld for those machines.")
    return {"status": "success" if complete else "error", "state": "SUCCESS" if complete else "PARTIAL",
            "data": out, "message": message, "warnings": warnings}
