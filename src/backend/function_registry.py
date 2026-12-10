from analytics.analytics_engine import (
    calculate_oee,
    get_oee_analytics,
    get_downtime_analytics,
    get_machine_downtime,
    get_rejection_analytics,
    get_machine_rejection,
    compare_machine_analytics,
    get_production_summary,
    get_machine_production_summary,
    get_db_date_range,
    get_all_machines,
    rank_machines_by_metric,
    investigate_machine_performance,
    get_shift_analytics,
    get_part_wise_oee,
    get_operator_wise_oee,
    get_work_order_production,
)
from backend.machine_status import get_all_machine_statuses
from analytics.analytics_engine import _period, _from_result, _err
from backend.manufacturing_source import get_service, ManufacturingSourceUnavailable
from factory_data.window import TimeWindow
from datetime import datetime, date, time, timedelta
import logging

_log = logging.getLogger(__name__)


def get_plant_production_summary(start_date, end_date, machine_ids=None, calculation_method="production_screen", user_id=None):
    """Alias: plant-wide production summary. Defaults to FactoryDB Production-screen logic; ``machine_ids`` limits
    the calculation to an authorization scope."""
    return get_production_summary(start_date=start_date, end_date=end_date, machine_ids=machine_ids,
                                  calculation_method=calculation_method, user_id=user_id)


STOPPED_STATES = ("IDLE", "ALARM", "OFFLINE")


def get_current_machine_status(machine_id=None, machine_ids=None, only_stopped=False, only_running=False,
                               only_alarms=False, states=None):
    """Current provider-backed state. Caller must pass an authorized scope.

    This deliberately has no date parameters and never falls back to historical
    status. A plant request is scoped by the authenticated assistant pipeline.
    """
    ids = [machine_id] if machine_id else list(machine_ids or [])
    if not ids:
        return {"status": "error", "message": "No authorized machines are available for current-status lookup."}
    wanted = [s for s in (str(x).upper() for x in (states or [])) if s in STOPPED_STATES + ("WORKING",)]
    results = get_all_machine_statuses(ids)
    rows = []
    for mid, result in results.items():
        record = result.to_dict()
        data = record.get("data") or {}
        code = data.get("state")
        # "Stopped" = confirmed not producing: idle/downtime (12), alarm (13) or offline (B). Machines whose
        # current state cannot be confirmed (stale, unavailable, unknown code) are kept in both filters so
        # missing data is never read as "none stopped/running"; the answer lists them separately.
        confirmed = record.get("status") == "SUCCESS" and code in STOPPED_STATES + ("WORKING",)
        if only_stopped and confirmed and code not in STOPPED_STATES:
            continue
        if only_running and confirmed and code != "WORKING":
            continue
        if wanted and confirmed and code not in wanted:       # e.g. alarm + offline only
            continue
        data = dict(data)
        data["last_update"] = data.get("last_history_timestamp")
        data["active_downtime"] = (
            {"code": data.get("downtime_code"), "name": data.get("downtime_name")}
            if code == "IDLE" else None
        )
        data["active_alarm"] = data.get("alarm_code") if code == "ALARM" else None
        record.pop("data", None)
        record.update(data)
        record["machine_id"] = mid
        if only_alarms:
            # Only a successful, fresh current provider result
            # can establish either an active alarm or no active alarm.
            if (record.get("status") == "SUCCESS" and data.get("is_current") is True
                    and code == "ALARM"):
                record["alarm_assessment"] = "ACTIVE"
            elif (record.get("status") == "SUCCESS" and data.get("is_current") is True
                  and code in ("WORKING", "IDLE", "OFFLINE")):
                record["alarm_assessment"] = "NONE_RECORDED"
            else:
                record["alarm_assessment"] = "UNKNOWN"
        rows.append(record)
    indeterminate = sum(1 for row in rows if row.get("status") != "SUCCESS")
    return {"status": "success", "data": rows, "count": len(rows), "indeterminate_count": indeterminate,
            "checked_count": len(results),
            "filter": "states" if wanted else "stopped" if only_stopped else "running" if only_running else None,
            "states": wanted or None,
            "message": "Current-state source results; non-success states are explicitly identified. "
                       "A filtered request retains indeterminate machines so unavailable status is not mistaken for none."}


def get_machine_alarm_history(machine_id, start_date, end_date):
    """Use the existing P2 FactoryDB alarm-episode calculation for history."""
    try:
        service = get_service()
        period = _period(service, start_date, end_date)
        if hasattr(period, "status"):
            return _from_result(period)
        out = _from_result(service.alarm_history([machine_id], period))
        data = out.get("data")
        if isinstance(data, dict) and data.get("records_listed") is False:
            # Long periods are summarised per code; keep the individual alarms of the period's last week so
            # "latest alarms" questions can still be answered from recorded episodes.
            tail = TimeWindow(max(period.start, period.end - timedelta(days=7)), period.end)
            recent = service.alarm_history([machine_id], tail)
            if recent.data and isinstance(recent.data, dict):
                data["latest_episodes"] = recent.data.get("episodes") or []
        return out
    except ManufacturingSourceUnavailable as exc:
        return _err(exc.message, state="UNAVAILABLE", reason_code=exc.category)


def _authorized_ids(user_id, requested=None):
    """Resolve an explicit user machine scope and fail closed on any mismatch."""
    if not user_id:
        return None
    from backend.authorization import get_authorized_machine_ids
    allowed = {str(mid).casefold(): str(mid) for mid in get_authorized_machine_ids(user_id)}
    if requested is None:
        return sorted(allowed.values())
    requested = list(dict.fromkeys(str(mid) for mid in requested if mid))
    if any(mid.casefold() not in allowed for mid in requested):
        return None
    return [allowed[mid.casefold()] for mid in requested]


def get_machine_setup_time(start_date, end_date, machine_id=None, machine_ids=None, user_id=None):
    """Expose only FactoryDB's existing setup-time service, scoped to authorized machines."""
    scope = _authorized_ids(user_id, [machine_id] if machine_id else machine_ids)
    if not scope:
        return _err("No authorized machines are available for setup analysis.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    start = date.fromisoformat(str(start_date)[:10])
    end = date.fromisoformat(str(end_date)[:10])
    if end < start:
        return _err("The setup-analysis end date precedes its start date.", state="INVALID_INPUT",
                    reason_code="INVALID_PERIOD")
    service = get_service()
    window = TimeWindow(datetime.combine(start, time.min), datetime.combine(end + timedelta(days=1), time.min))
    _prefetch_scope(service, scope, window)
    return _from_result(service.setup_time(scope, window))


def get_plant_setup_time(start_date, end_date, machine_ids=None, user_id=None):
    """Plant-wide setup time: the same FactoryDB setup-time service over every machine the user may see."""
    return get_machine_setup_time(start_date, end_date, machine_ids=machine_ids, user_id=user_id)


def get_alarm_analytics(start_date, end_date, machine_ids=None, user_id=None):
    """Plant-wide alarm history: FactoryDB alarm records of every authorized machine for the period (the same alarm
    service as one machine's history), summarised per machine and per alarm code. Machines without alarm records
    are counted separately, never as zero alarms."""
    scope = _authorized_ids(user_id, machine_ids)
    if not scope:
        return _err("No authorized machines are available for alarm history.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    try:
        service = get_service()
        period = _period(service, start_date, end_date)
        if hasattr(period, "status"):
            return _from_result(period)
        _prefetch_scope(service, scope, period)
        result = service.alarm_history(scope, period)
    except ManufacturingSourceUnavailable as exc:
        return _err(exc.message, state="UNAVAILABLE", reason_code=exc.category)
    per_machine = ((result.data or {}).get("machines") if len(scope) > 1 else
                   {scope[0]: {"status": result.status.value, "data": result.data, "reason_code": result.reason_code}})
    machines, by_code, without, failed = [], {}, [], []
    for mid, entry in (per_machine or {}).items():
        status, data = entry.get("status"), entry.get("data") or {}
        if status == "NO_DATA" or (status == "SUCCESS" and not data.get("alarm_count")):
            without.append(mid)
            continue
        if status not in ("SUCCESS", "PARTIAL") or not data:
            failed.append(mid)
            continue
        codes = data.get("by_code") or []
        top = codes[0] if codes else {}
        machines.append({"machine_id": mid, "machine_name": data.get("machine_name") or mid,
                         "alarm_count": data.get("alarm_count") or 0, "top_code": top.get("alarm_code"),
                         "top_code_description": top.get("description"), "top_code_count": top.get("count"),
                         "partial": status == "PARTIAL"})
        for code in codes:
            key = str(code.get("alarm_code"))
            agg = by_code.setdefault(key, {"alarm_code": code.get("alarm_code"), "description": code.get("description"),
                                           "count": 0, "machines": 0})
            agg["count"] += code.get("count") or 0
            agg["machines"] += 1
    if not machines and not without:
        return _err("Alarm history could not be read for the authorized machines.", state="UNAVAILABLE",
                    reason_code="ALARM_HISTORY_UNAVAILABLE")
    machines.sort(key=lambda r: (-r["alarm_count"], r["machine_name"]))
    data = {"start_date": str(start_date), "end_date": str(end_date), "machines": machines,
            "by_code": sorted(by_code.values(), key=lambda c: (-c["count"], str(c["alarm_code"]))),
            "total_alarm_count": sum(r["alarm_count"] for r in machines),
            "machines_with_alarms": len(machines), "machines_without_alarm_records": without,
            "machines_not_read": failed, "machines_checked": len(scope)}
    return {"status": "success", "state": "PARTIAL" if failed else "SUCCESS", "data": data,
            "message": "" if not failed else f"Alarm history could not be read for {len(failed)} machine(s)."}


def _prefetch_scope(service, scope, window):
    """Run the per-machine checks and daily-view evaluations a multi-machine calculation of ``window`` will ask
    for concurrently (the repository's own prefetch, as plant OEE does), so the unchanged machine-by-machine
    calculation reads them from its memo. Same statements and windows; any failure only skips the prefetch.
    Measured 2026-11-12: fleet setup time for a week ran the 37 machines' checks one after another."""
    repo = getattr(service, "repo", None)
    if len(scope or []) < 2 or not hasattr(repo, "prefetch_windows"):
        return
    pairs = [(mid, window) for mid in scope]
    try:
        repo.prefetch_windows(pairs)
        if hasattr(repo, "prefetch_checks"):
            repo.prefetch_checks(pairs)
    except Exception:
        _log.warning("Prefetch failed; falling back to reading each window separately", exc_info=True)


def get_production_order_progress(order=None, machine_ids=None, status=None, limit=50, latest=False,
                                 tasks_only=False, start_date=None, end_date=None, date_basis=None, user_id=None):
    """Read existing ERP task/order rows for the requesting user's assigned machines."""
    scope = _authorized_ids(user_id, machine_ids)
    if not scope:
        return _err("No authorized machines are available for order lookup.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    if date_basis == "order_created":
        return _err("FactoryDB records readtimesatmp when an ERP row is imported and closedtimestamp when it is closed; neither is the SAP production-order creation date. Creation-date filtering is unavailable.",
                    state="UNAVAILABLE", reason_code="ORDER_CREATION_DATE_UNVERIFIED")
    valid_date_bases = {"planned_date", "execution_start", "execution_finish", "record_period"}
    if bool(start_date) != bool(end_date):
        return _err("Provide both start_date and end_date for production-task date filtering.",
                    state="INVALID_INPUT", reason_code="INVALID_PERIOD")
    if start_date and date_basis not in valid_date_bases:
        return _err("Choose planned_date, execution_start, or execution_finish for the production-task date filter.",
                    state="INVALID_INPUT", reason_code="ORDER_DATE_BASIS_REQUIRED")
    if date_basis is not None and date_basis not in valid_date_bases:
        return _err("Production-task date_basis must be planned_date, execution_start, or execution_finish.",
                    state="INVALID_INPUT", reason_code="INVALID_DATE_BASIS")
    if start_date:
        try:
            start = date.fromisoformat(str(start_date)[:10])
            end = date.fromisoformat(str(end_date)[:10])
        except (TypeError, ValueError):
            return _err("Production-task dates must be valid ISO calendar dates (YYYY-MM-DD).",
                        state="INVALID_INPUT", reason_code="INVALID_PERIOD")
        if end < start:
            return _err("The production-task end date precedes its start date.",
                        state="INVALID_INPUT", reason_code="INVALID_PERIOD")
    # "Latest": FactoryDB records no order-creation date, but each task's execution start (sctstartexecution) is a
    # verified execution timestamp. Latest = most recently started tasks first; not-started tasks have no start
    # time and come last. The answer states this ordering basis.
    query_args = {"order": order, "machine_ids": scope, "status": status,
                  "limit": limit, "tasks_only": tasks_only}
    if latest:
        query_args["order_by"] = "execution_start"
    if start_date is not None or end_date is not None or date_basis is not None:
        query_args.update(start_date=start_date, end_date=end_date, date_basis=date_basis)
    return _from_result(get_service().production_orders(**query_args))


def get_production_output(machine_ids=None, start_date=None, end_date=None, date_basis=None,
                          status=None, limit=100, user_id=None):
    """Read verified FactoryDB output rows for the user's authorized machines."""
    scope = _authorized_ids(user_id, machine_ids)
    if not scope:
        return _err("No authorized machines are available for production-output lookup.",
                    state="UNAUTHORIZED", reason_code="NO_AUTHORIZED_MACHINES")
    return _from_result(get_service().production_output(
        machine_ids=scope, start_date=start_date, end_date=end_date, date_basis=date_basis,
        status=status, limit=limit))


def get_metric_trend(metric, start_date, end_date, granularity="day", machine_id=None, machine_ids=None,
                     threshold=None, user_id=None):
    """Per-period values of one metric (analytics/trends.py), limited to the user's authorized machines."""
    from analytics.trends import get_metric_trend as trend
    requested = [machine_id] if machine_id else (machine_ids or None)
    scope = _authorized_ids(user_id, requested) if user_id else requested
    if not scope:
        return _err("No authorized machines are available for this trend.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    return trend(metric, start_date, end_date, granularity, machine_ids=scope, threshold=threshold, user_id=user_id)


def get_data_coverage(machine_ids=None, user_id=None):
    """First and last recorded history timestamp per authorized machine (no records = stated, never zero)."""
    scope = _authorized_ids(user_id, machine_ids or None) if user_id else (machine_ids or None)
    if not scope:
        return _err("No authorized machines are available for a coverage check.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    try:
        repo = get_service().repo
        names = {m.machine_id: m.machine_name for m in repo.list_machines()}
        rows = []
        for mid in scope:
            b = repo.machine_history_bounds(mid)
            rows.append({"machine_id": b.get("machine_id") or mid, "machine_name": names.get(mid, mid),
                         "has_records": b.get("status") == "OK",
                         "first_record": b["min"].isoformat(sep=" ", timespec="seconds") if b.get("min") else None,
                         "last_record": b["max"].isoformat(sep=" ", timespec="seconds") if b.get("max") else None,
                         "note": None if b.get("status") == "OK" else b.get("message")})
    except ManufacturingSourceUnavailable as exc:
        return _err(exc.message, state="UNAVAILABLE", reason_code=exc.category)
    return {"status": "success", "state": "SUCCESS", "message": "", "warnings": [],
            "data": {"machines": rows, "with_records": sum(r["has_records"] for r in rows),
                     "without_records": sum(not r["has_records"] for r in rows),
                     "basis": "First and last timestamps of each machine's FactoryDB history table; these are observed "
                              "records, not configured or commissioning dates."}}


_STATE_ORDER = ("WORKING", "IDLE", "ALARM", "OFFLINE", "UNKNOWN")


def get_status_history(start_date, end_date, machine_id=None, machine_ids=None, user_id=None):
    """Recorded machine states over a past period: how long each machine was running, idle, in alarm and offline
    (FactoryDB status history, the same breakdown the status service gives one machine), plus the combined time
    across the machines. Never the current state - that is get_current_machine_status."""
    if machine_id:
        scope = _authorized_ids(user_id, [machine_id]) if user_id else [machine_id]
    else:
        scope = _authorized_ids(user_id, machine_ids)
    if not scope:
        return _err("No authorized machines are available for status history.", state="UNAUTHORIZED",
                    reason_code="NO_AUTHORIZED_MACHINES")
    try:
        service = get_service()
        period = _period(service, start_date, end_date)
        if hasattr(period, "status"):
            return _from_result(period)
        if len(scope) > 1:
            _prefetch_scope(service, scope, period)
        results = {mid: service.machine_status(mid, mode="historical", window=period) for mid in scope}
        names = {m.machine_id: m.machine_name for m in service.repo.list_machines()}
    except ManufacturingSourceUnavailable as exc:
        return _err(exc.message, state="UNAVAILABLE", reason_code=exc.category)
    machines, without, failed, warnings, totals = [], [], [], [], {}
    for mid, res in results.items():
        status = res.status.value
        data = res.data or {}
        if status == "NO_DATA":
            without.append(mid)
            continue
        if status not in ("SUCCESS", "PARTIAL") or not data.get("total_seconds"):
            failed.append(mid)
            continue
        by_state = {s: int(data["seconds_by_state"][s]) for s in _STATE_ORDER
                    if data.get("seconds_by_state", {}).get(s)}
        for s, secs in by_state.items():
            totals[s] = totals.get(s, 0) + secs
        machines.append({"machine_id": mid, "machine_name": names.get(mid, mid), "seconds_by_state": by_state,
                         "total_seconds": int(data.get("total_seconds") or sum(by_state.values())),
                         "partial": status == "PARTIAL"})
        warnings += [w for w in res.warnings if w not in warnings]
    if not machines:
        if without and not failed:
            return _err("No machine status was recorded in that period.", state="NO_DATA", reason_code="NO_DATA")
        return _err("Status history could not be read for the requested machines.", state="ERROR",
                    reason_code="STATUS_HISTORY_UNAVAILABLE")
    data = {"start_date": start_date, "end_date": end_date, "machines": machines,
            "totals": {s: totals[s] for s in _STATE_ORDER if s in totals},
            "total_seconds": sum(totals.values()), "machines_without_records": without, "machines_failed": failed}
    out = {"status": "success", "state": "SUCCESS", "data": data, "message": "", "warnings": warnings}
    if failed or any(m["partial"] for m in machines):
        out.update(status="error", state="PARTIAL", reason_code="MACHINE_RESULTS_MIXED",
                   message="Not every machine returned a complete status history for the period.")
    return out


FUNCTION_REGISTRY = {
    "get_status_history":               get_status_history,
    "get_data_coverage":                get_data_coverage,
    "get_metric_trend":                 get_metric_trend,
    "get_machine_setup_time":           get_machine_setup_time,
    "get_production_order_progress":    get_production_order_progress,
    "get_production_output":             get_production_output,
    "get_machine_alarm_history":         get_machine_alarm_history,
    "get_alarm_analytics":               get_alarm_analytics,
    "get_plant_setup_time":              get_plant_setup_time,
    "get_current_machine_status":        get_current_machine_status,
    "calculate_oee":                          calculate_oee,
    "get_oee_analytics":                      get_oee_analytics,
    "get_downtime_analytics":                 get_downtime_analytics,
    "get_machine_downtime":                   get_machine_downtime,
    "get_rejection_analytics":                get_rejection_analytics,
    "get_machine_rejection":                  get_machine_rejection,
    "compare_machine_analytics":              compare_machine_analytics,
    "get_production_summary":                 get_production_summary,
    "get_plant_production_summary":           get_plant_production_summary,
    "get_machine_production_summary":         get_machine_production_summary,
    "rank_machines_by_metric":                rank_machines_by_metric,
    "investigate_machine_performance":        investigate_machine_performance,
    "get_shift_analytics":                    get_shift_analytics,
    "get_part_wise_oee":                      get_part_wise_oee,
    "get_operator_wise_oee":                  get_operator_wise_oee,
    "get_work_order_production":              get_work_order_production,
}
