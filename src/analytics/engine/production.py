"""Production: one machine and plant-wide (FactoryDB Production screen / Part Count Query by default).

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

import logging

from factory_data.results import Result, Status
from analytics.engine._common import (
    _day_windows, _err, _from_result, _guard, _minutes, _period, _resolve_machine, _scope, get_service,
)
from analytics.engine.catalogue import get_db_date_range


# production
@_guard
def get_machine_production_summary(machine_id, start_date, end_date, calculation_method="production_screen", user_id=None):
    if calculation_method == "production_screen":
        from factory_data.production_screen import calculate
        out = calculate(user_id, [machine_id], start_date, end_date)
        data = out.get("data") if isinstance(out, dict) else None
        if isinstance(data, dict) and data.get("total_production"):
            # Rejections entered for the same period, so the answer can state good parts (production minus rejected).
            try:
                svc = get_service()
                mid = _resolve_machine(svc, machine_id)
                w = _period(svc, start_date, end_date)
                if mid and not isinstance(w, Result):
                    rej = svc.rejections([mid], w)
                    if rej.status == Status.SUCCESS and isinstance(rej.data, dict):
                        data["total_rejection"] = rej.data.get("total_rejected")
            except Exception:                              # good parts are optional; production stands on its own
                logging.getLogger(__name__).debug("rejections for production summary unavailable", exc_info=True)
        return out
    if calculation_method != "reporting":
        return _err("Select a supported production calculation method.", state="INVALID_INPUT",
                    reason_code="INVALID_CALCULATION_METHOD")
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    days = _day_windows(svc, start_date, end_date)
    if isinstance(days, Result):
        return _from_result(days)
    daily, total, warnings, incomplete = [], 0, [], False
    for d, w in days:
        r = svc.production([mid], w, by_program=False)
        dt = svc.downtime([mid], w)
        if r.status in (Status.SUCCESS,) and r.data:
            total += r.data["part_count"]
            daily.append({"date": d.isoformat(), "production": r.data["part_count"],
                          "downtime": _minutes((dt.data or {}).get("total_downtime_seconds"))})
            warnings += r.warnings
        else:
            incomplete = incomplete or r.status != Status.NO_DATA
            daily.append({"date": d.isoformat(), "production": None, "state": r.status.value,
                          "reason_code": r.reason_code})
    if not any(x["production"] is not None for x in daily):
        return _err("No production data was found for this machine and period.", state="NO_DATA",
                    reason_code="NO_MATCHING_RECORDS", data={"daily_data": daily})
    rej = svc.rejections([mid], _period(svc, start_date, end_date))
    total_rej = (rej.data or {}).get("total_rejected") if rej.status == Status.SUCCESS else None
    payload = {"calculation_method": "reporting", "calculation_method_label": "FactoryDB reporting/OEE",
               "machine_id": mid, "start_date": str(start_date), "end_date": str(end_date),
               "total_production": total, "total_rejection": total_rej,
               "total_good": None if total_rej is None else total - total_rej,
               "rejection_rate": None if not total or total_rej is None else round(total_rej / total * 100, 2),
               "daily_data": daily}
    ok = not incomplete
    return {"status": "success" if ok else "error", "state": "SUCCESS" if ok else "PARTIAL",
            "data": payload, "message": "" if ok else "Some days could not be calculated.",
            "warnings": sorted(set(warnings))}


@_guard
def get_production_summary(start_date=None, end_date=None, machine_ids=None,
                           calculation_method="production_screen", user_id=None):
    if calculation_method == "production_screen":
        from factory_data.production_screen import calculate
        return calculate(user_id, machine_ids or [], start_date, end_date)
    if calculation_method != "reporting":
        return _err("Select a supported production calculation method.", state="INVALID_INPUT",
                    reason_code="INVALID_CALCULATION_METHOD")
    svc = get_service()
    if start_date is None or end_date is None:
        rng = get_db_date_range()
        if rng["min_date"] is None:
            return _err("The FactoryDB database has no machine history.", state="NO_DATA", reason_code="NO_HISTORY")
        start_date, end_date = start_date or rng["min_date"], end_date or rng["max_date"]
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    scope, err = _scope(svc, machine_ids)
    if err:
        return err
    res = svc.production(scope[0], w, all_machines=scope[1], by_program=False, always_group=True)
    if res.data is None or "machines" not in res.data:
        return _from_result(res)
    machines, total = [], 0
    for mid, r in res.data["machines"].items():
        if r["status"] == "SUCCESS":
            total += r["data"]["part_count"]
            machines.append({"machine_id": mid, "machine_name": r["data"]["machine_name"],
                             "production": r["data"]["part_count"]})
        else:
            machines.append({"machine_id": mid, "production": None, "state": r["status"]})
    rej = svc.rejections(scope[0], w, all_machines=scope[1], always_group=True)
    trej = ((rej.data or {}).get("plant") or {}).get("total_rejected")
    by = {mid: (r["data"] or {}).get("total_rejected") for mid, r in (rej.data or {}).get("machines", {}).items()
          if r["status"] == "SUCCESS"}
    for m in machines:
        if m["production"] is not None and m["machine_id"] in by:
            m["rejection"] = by[m["machine_id"]]
    complete = res.status == Status.SUCCESS
    payload = {"calculation_method": "reporting", "calculation_method_label": "FactoryDB reporting/OEE",
               "start_date": str(start_date), "end_date": str(end_date), "total_production": total,
               "total_rejection": trej, "total_good": None if trej is None else total - trej,
               "overall_rejection_rate": None if not total or trej is None else round(trej / total * 100, 2),
               "machines": machines}
    return {"status": "success" if complete else "error", "state": "SUCCESS" if complete else "PARTIAL",
            "data": payload, "message": "" if complete else "Not every machine returned a complete result.",
            "warnings": list(res.warnings)}
