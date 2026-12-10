"""Downtime: one machine and plant-wide.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from factory_data.results import Result, Status
from analytics.engine._common import (
    _err, _from_result, _guard, _minutes, _period, _prefetch_fleet, _resolve_machine, _scope, get_service,
)


# downtime and rejections
@_guard
def get_machine_downtime(machine_id, start_date, end_date):
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    res = svc.downtime([mid], w)
    if res.status not in (Status.SUCCESS, Status.PARTIAL) or not res.data:
        return _from_result(res)
    d = res.data
    payload = {"machine_id": mid, "start_date": str(start_date), "end_date": str(end_date),
               "total_downtime_minutes": _minutes(d["total_downtime_seconds"]),
               "downtime_by_reason": [{"reason": r["name"], "code": r["code"], "minutes": _minutes(r["seconds"])}
                                      for r in d["reasons"]],
               "factory": {"idle_seconds": d["idle_seconds"], "alarm_seconds": d["alarm_seconds"],
                           "seconds_by_downtime_type": d["seconds_by_downtime_type"],
                           "unattributed_seconds": d["unattributed_seconds"]}}
    st = d.get("status_seconds_by_status") or {}
    payload.update({"period_minutes": _minutes(d.get("period_seconds")),
                    "recorded_minutes": _minutes(d.get("recorded_seconds")),
                    "running_minutes": _minutes(st.get("11", 0)), "offline_minutes": _minutes(st.get("B", 0))})
    return _from_result(res, payload)


@_guard
def get_downtime_analytics(start_date, end_date, machine_ids=None):
    svc = get_service()
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    scope, err = _scope(svc, machine_ids)
    if err:
        return err
    svc = _prefetch_fleet(svc, scope[0], w)
    res = svc.downtime(scope[0], w, all_machines=scope[1], always_group=True)
    if res.data is None or "machines" not in res.data:
        return _from_result(res)
    out = []
    coverage = {"requested": len(res.data["machines"]), "succeeded": 0,
                "no_data": 0, "unavailable": 0, "failed": 0}
    for mid, r in res.data["machines"].items():
        if r["status"] in ("SUCCESS", "PARTIAL") and r.get("data") and "total_downtime_seconds" in r["data"]:
            # PARTIAL = FactoryDB values over the machine's recorded part of the period (gaps are not zero)
            d = r["data"]
            coverage["succeeded"] += 1
            out.append({"machine_id": mid, "machine_name": d["machine_name"],
                        "downtime_minutes": _minutes(d["total_downtime_seconds"]),
                        "reasons": [x["name"] for x in d["reasons"]], "state": r["status"],
                        "coverage": "recorded data only" if r["status"] == "PARTIAL" else "complete"})
        else:
            state = str(r.get("status") or "ERROR").upper()
            bucket = "no_data" if state == "NO_DATA" else "unavailable" if state in {"UNAVAILABLE", "STALE"} else "failed"
            coverage[bucket] += 1
            out.append({"machine_id": mid, "machine_name": (r.get("data") or {}).get("machine_name"),
                        "downtime_minutes": None, "reasons": [], "state": state,
                        "reason_code": r.get("reason_code"), "message": r.get("message") or state})
    payload = {"machines": out, "coverage": coverage,
               "total_downtime_minutes": (sum(row["downtime_minutes"] or 0 for row in out)
                                          if coverage["succeeded"] else None)}
    if not coverage["succeeded"]:
        if coverage["failed"]:
            return _err(
                f"Downtime queries failed for {coverage['failed']} of {coverage['requested']} machines; "
                "zero downtime cannot be established. Per-machine error details are included in the results.",
                state="ERROR", reason_code="MACHINE_QUERY_FAILED", data=payload)
        if coverage["unavailable"]:
            return _err(
                f"Downtime source was unavailable for {coverage['unavailable']} of "
                f"{coverage['requested']} machines; zero downtime cannot be established.",
                state="UNAVAILABLE", reason_code="MACHINE_SOURCE_UNAVAILABLE", data=payload)
        return _err("No machine returned downtime data for this period; zero downtime cannot be established.",
                    state=res.status.value, reason_code=res.reason_code or "NO_DATA", data=payload)
    complete = res.status == Status.SUCCESS
    return {"status": "success" if complete else "error", "state": "SUCCESS" if complete else "PARTIAL",
            "data": payload, "message": "" if complete else (
            f"Partial downtime coverage: {coverage['succeeded']} of {coverage['requested']} machines succeeded; "
            f"{coverage['no_data']} had no data, {coverage['unavailable']} were unavailable or stale, "
            f"and {coverage['failed']} failed. The total is partial."
            if coverage["succeeded"] < coverage["requested"] else
            f"Partial downtime coverage: all {coverage['requested']} machines returned values, but recorded data "
            "covers only part of the period; unrecorded time is not counted as downtime, so the total is partial."),
            "warnings": list(res.warnings)}
