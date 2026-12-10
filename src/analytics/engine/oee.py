"""OEE: one machine (with FactoryDB's daily average for multi-day periods) and plant-wide.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict

from factory_data.results import Result, Status
from analytics.engine._common import (
    _day_windows, _err, _from_result, _guard, _period, _prefetch_fleet, _resolve_machine, _scope, _to_date,
    get_service,
)


# OEE
def _oee_payload(machine_id, start, end, d: Dict[str, Any]) -> Dict[str, Any]:
    ins = d.get("inputs_seconds", {})
    return {
        "machine_id": machine_id, "start_date": str(start), "end_date": str(end),
        "availability": d.get("availability_pct"), "performance": d.get("performance_pct"),
        "quality": d.get("quality_pct"), "oee": d.get("oee_pct"),
        "utilization": d.get("utilisation_pct"),
        "effective_utilization": d.get("effective_utilisation_pct"),
        "capacity_utilization": d.get("capacity_utilisation_pct"),
        "production_count": d.get("part_count_total"), "rejection_count": d.get("rejected_count"),
        "good_count": (None if d.get("part_count_total") is None else
                       d["part_count_total"] - d.get("rejected_count", 0)),
        "no_signal": bool(d.get("no_signal")),
        "factory": {"inputs_seconds": ins, "effective_utilisation_pct": d.get("effective_utilisation_pct"),
                    "capacity_utilisation_pct": d.get("capacity_utilisation_pct"),
                    "uptime_pct": d.get("uptime_pct"), "oee_perf_calc": d.get("oee_perf_calc"),
                    "coverage_reason": d.get("coverage_reason"),
                    "days_without_records": d.get("days_without_records"),
                    "requested_days": d.get("requested_days"),
                    "performance_basis_missing": d.get("performance_basis_missing"),
                    "newest_record_age_seconds": d.get("newest_record_age_seconds"),
                    "stale_after_seconds": d.get("stale_after_seconds")},
    }


@_guard
def calculate_oee(machine_id, start_date, end_date):
    svc = get_service()
    mid = _resolve_machine(svc, machine_id)
    if mid is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    res = svc.oee([mid], w)
    payload = (_oee_payload(mid, start_date, end_date, res.data or {})
               if res.status in (Status.SUCCESS, Status.PARTIAL) and res.data else None)
    if payload is not None and _to_date(start_date) != _to_date(end_date):
        _apply_daily_average(svc, mid, start_date, end_date, payload)
    if payload is not None:
        _apply_monthly_utilization(svc, mid, start_date, end_date, payload)
    return _from_result(res, payload)


_UTILIZATION_KEYS = (("utilization", "utilisation_pct"), ("effective_utilization", "effective_utilisation_pct"),
                     ("capacity_utilization", "capacity_utilisation_pct"))


def _whole_month(start, end) -> bool:
    s, e = _to_date(start), _to_date(end)
    if s is None or e is None or s.day != 1:
        return False
    return e == (s.replace(day=28) + _dt.timedelta(days=4)).replace(day=1) - _dt.timedelta(days=1)


def _apply_monthly_utilization(svc, mid, start_date, end_date, payload: Dict[str, Any]) -> None:
    """FactoryDB's Monthly Utilization report (MonthlyUtilController) loops `date <= startDateMonth.AddMonths(1)`, so a
    month also includes the first production day of the next month (May 2026 = 1 May 07:00 - 2 June 07:00). For a
    question covering exactly one calendar month, utilization, effective and capacity utilization follow that report;
    OEE, A/P/Q and part counts stay on the calendar month (FactoryDB's OEE report has no extra day). Skipped while the
    extra day has not ended (FactoryDB stops at the current day too)."""
    if not _whole_month(start_date, end_date):
        return
    extra_day = _to_date(end_date) + _dt.timedelta(days=1)
    w = _period(svc, start_date, extra_day)
    if isinstance(w, Result) or w.end > _dt.datetime.now():
        return
    r = svc.oee([mid], w)
    d = r.data or {}
    if r.status not in (Status.SUCCESS, Status.PARTIAL) or d.get("utilisation_pct") is None:
        return
    payload["calendar_month_utilization"] = {k: payload.get(k) for k, _ in _UTILIZATION_KEYS}
    for key, src in _UTILIZATION_KEYS:
        payload[key] = d.get(src)
        payload["factory"][src] = d.get(src)
    payload["utilization_basis"] = {"kind": "factory_data_monthly", "extra_day": extra_day.isoformat(),
                                    "window_start": w.start.isoformat(sep=" "), "window_end": w.end.isoformat(sep=" "),
                                    # the report's Total Output covers the same window (calendar month + 1 day)
                                    "output": d.get("part_count_total")}


_DAILY_COMPONENTS = ("oee", "availability", "performance", "quality")


def _apply_daily_average(svc, mid, start_date, end_date, payload: Dict[str, Any]) -> None:
    """FactoryDB's OEE report (date-wise) shows one row per production day and an 'Average OEE' banner that is the
    PLAIN mean of those daily OEE values - not one OEE over the pooled period. The headline follows FactoryDB; the
    pooled whole-period values stay in ``payload['pooled']`` for the details.

    Days without machine records have no FactoryDB daily value and are left out of the mean (never counted as 0).
    Ranges longer than the shift-analytics day limit keep the pooled value as the headline (one OEE evaluation per
    day), with ``daily_average_skipped`` explaining why."""
    from analytics.engine import daily_oee
    days = _day_windows(svc, start_date, end_date)
    if isinstance(days, Result) or len(days) < 2:
        return
    if len(days) > daily_oee.max_days():
        payload["daily_average_skipped"] = daily_oee.pooled_note(len(days))
        return
    avg = daily_oee.average(svc, mid, days)
    if avg is None:
        return
    payload["pooled"] = {k: payload.get(k) for k in _DAILY_COMPONENTS}
    payload.update(avg["values"])
    payload["daily"] = avg["daily"]
    payload["oee_basis"] = daily_oee.BASIS_DAILY
    payload["days_in_average"] = len(avg["daily"])
    payload["days_without_value"] = len(days) - len(avg["daily"])


def _plant_daily_average(svc, data, w):
    """Each machine's multi-day OEE block becomes its daily average before FactoryDB's plant mean is taken
    (factory_data/plant.py, shiftwiseaverage), so the plant figure is built from the same machine values a ranking or a
    single-machine question shows. Returns the basis used, or None (single day)."""
    from analytics.engine import daily_oee
    from factory_data import plant as factory_data_plant
    machines = data.get("machines") or {}
    table = {mid: {k: (r.get("data") or {}).get(daily_oee._SOURCE_KEYS[k]) for k in daily_oee.COMPONENTS}
             for mid, r in machines.items()
             if str(r.get("status") or "").upper() in ("SUCCESS", "PARTIAL")
             and (r.get("data") or {}).get("oee_pct") is not None}
    if not table:
        return None
    basis = daily_oee.apply_to_table(svc, table, w)
    if basis != daily_oee.BASIS_DAILY:
        return basis
    for mid, values in table.items():
        if "_pooled_oee" not in values:
            continue
        d = machines[mid].setdefault("data", {})
        d["pooled_oee"] = values["_pooled_oee"]
        d.update({daily_oee._SOURCE_KEYS[k]: values[k] for k in daily_oee.COMPONENTS if values.get(k) is not None})
    data["plant"] = factory_data_plant.oee_shiftwise_average(machines)
    return basis


@_guard
def get_oee_analytics(start_date, end_date, machine_ids=None):
    svc = get_service()
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    scope, err = _scope(svc, machine_ids)
    if err:
        return err
    svc = _prefetch_fleet(svc, scope[0], w, oee=True)
    res = svc.oee(scope[0], w, all_machines=scope[1], always_group=True)
    if res.data is None or "machines" not in (res.data or {}):
        return _from_result(res)
    oee_basis = _plant_daily_average(svc, res.data, w)
    plant = res.data.get("plant") or {}
    if not plant.get("machines_included"):
        return _err("No machine returned a complete OEE for this period.", state=res.status.value,
                    reason_code=res.reason_code or "NO_DATA", data=res.data)
    # FactoryDB OEEController shiftwiseaverage: plain mean over every machine; a machine with no recorded activity
    # counts as availability 0, performance 0, quality 100, OEE 0 (see factory_data/plant.py).
    payload = {"scope": "plant", "start_date": str(start_date), "end_date": str(end_date),
               "oee": plant["average_oee_pct"],
               "availability": plant["average_availability_pct"],
               "performance": plant["average_performance_pct"],
               "quality": plant["average_quality_pct"],
               "machines_counted": plant["machines_counted"],
               "machines_without_data": plant["machines_without_data_counted_as_no_activity"],
               "machines_failed": plant["machines_failed"],
               "factory": {"rule": plant["rule"], "complete": plant["complete"],
                           "machines_included": plant["machines_included"],
                           "status_by_machine": res.data["status_by_machine"]}}
    warnings = list(res.warnings)
    if oee_basis:
        from analytics.engine import daily_oee
        payload["oee_basis"] = oee_basis
        warnings.append(daily_oee.basis_note(oee_basis, w, svc))
    if payload["machines_without_data"]:
        warnings.append(f"{len(payload['machines_without_data'])} machine(s) recorded no activity in this period and "
                        "count as 0% OEE in the plant average, as in FactoryDB: "
                        + ", ".join(payload["machines_without_data"]) + ".")
    out = {"status": "success" if plant["complete"] else "error",
           "state": "SUCCESS" if plant["complete"] else "PARTIAL",
           "data": payload, "message": "" if plant["complete"] else
           "The OEE of some machines could not be read; the plant figure leaves them out: "
           + ", ".join(plant["machines_failed"]) + ".",
           "warnings": warnings}
    return out
