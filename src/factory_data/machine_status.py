"""Machine-status response data (P2 Day 1, Task 2).

Two distinct query modes, never mixed:

* ``current``    -> asks the :class:`LiveStatusProvider`.
* ``historical`` -> reads ``machinerealtimehistory`` / the daily views for a
  point in time or a period. The answer is labelled historical and is never
  presented as the current state.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from .common import missing_views_failure, prepare
from .live_provider import LiveStatusProvider
from .machine_state import MachineState, map_status_code
from .results import DataClass, Result, Status
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE_HISTORY = "factory:machinerealtimehistory"


def get_current_machine_status(repo, provider: LiveStatusProvider, machine_id: str) -> Result:
    """Current state through the configured provider.

    When a repository is present the machine must be configured in FactoryDB.
    """
    if not machine_id or not str(machine_id).strip():
        return Result.invalid("A machine id is required.", reason_code="MACHINE_ID_REQUIRED")
    machine = None
    if repo is not None:
        try:
            machine = repo.get_machine(machine_id)
        except Exception as exc:
            return Result.error(f"Machine configuration could not be read: {describe_error(exc)}",
                                reason_code=error_code(exc), source="factory:devicesettings")
        if machine is None:
            return Result.invalid(f"Machine '{machine_id}' is not configured in FactoryDB.",
                                  reason_code="UNKNOWN_MACHINE")
    res = provider.read(machine_id)
    if repo is not None and res.reason_code == "MACHINE_NOT_IN_DASHBOARD":
        # A missing realtime/dashboard row is not enough to say whether the
        # machine has ever reported. Inspect history only to distinguish no
        # history from an old historical observation; never promote history
        # into current state.
        try:
            latest = repo.latest_history_timestamp(machine_id)
            if latest is None:
                return Result.no_data("No current dashboard row and no historical machine records were found.",
                                      reason_code="NO_CURRENT_OR_HISTORICAL_RECORDS", source=SOURCE_HISTORY,
                                      data_class=DataClass.CURRENT)
            historical = repo.history_status_at(machine_id, latest)
            raw = historical.get("status") if historical else None
            state = map_status_code(raw).value
            stale_data = {"machine_id": machine_id, "status_code": raw, "last_recorded_state": state,
                          "last_update": latest.isoformat(), "is_current": False}
            return Result.stale(stale_data,
                                "Historical records exist, but no current dashboard row is available. "
                                "The last recorded state is not evidence of the current state.",
                                reason_code="CURRENT_ROW_MISSING_HISTORY_STALE", source=SOURCE_HISTORY)
        except Exception as exc:
            return Result.error(f"Current status could not be distinguished from historical data: {describe_error(exc)}",
                                reason_code=error_code(exc), source=SOURCE_HISTORY)
    if res.data is not None and machine is not None and not res.data.get("machine_name"):
        res.data = {**res.data, "machine_name": machine.machine_name}
    return res


def get_historical_machine_status(repo, machine_id: str, at: datetime,
                                  tolerance_seconds: Optional[int] = None) -> Result:
    """State recorded at (or just before) ``at``.

    ``tolerance_seconds`` bounds how old the nearest row may be; by default the
    freshness threshold is used, and when that is unavailable the lookup returns
    the nearest earlier row but flags the gap.
    """
    machine = repo.get_machine(machine_id)
    if machine is None:
        return Result.invalid(f"Machine '{machine_id}' is not configured in FactoryDB.",
                              reason_code="UNKNOWN_MACHINE")
    row = repo.history_status_at(machine_id, at)
    if row is None:
        return Result.no_data("No history was recorded at or before that time.",
                              source=SOURCE_HISTORY)
    gap = int((at - row["timestamp"]).total_seconds())
    tol = tolerance_seconds if tolerance_seconds is not None \
        else repo.settings.effective_stale_after_seconds()
    state = map_status_code(row["status"])
    data = {
        "machine_id": machine_id, "machine_name": machine.machine_name,
        "requested_time": at.isoformat(), "record_time": row["timestamp"].isoformat(),
        "gap_seconds": gap, "status_code": row["status"], "state": state.value,
        "original_status_code": row.get("original_status"),
        "note": "Historical state. This is not the machine's current state.",
    }
    if tol is not None and gap > tol:
        return Result.no_data(
            f"The nearest record is {gap} s before the requested time (limit {tol} s), "
            f"so the state at that time cannot be established.",
            reason_code="NO_RECORD_NEAR_TIME", source=SOURCE_HISTORY)
    res = Result.success(data, source=SOURCE_HISTORY)
    if tol is None:
        res.warnings.append("No tolerance is configured; the nearest earlier record is used "
                            f"({gap} s before the requested time).")
    return res


def get_status_breakdown(repo, machine_id: str, window: TimeWindow) -> Result:
    """Seconds recorded in each state over a historical window."""
    prepared = prepare(repo, machine_id, window)
    if prepared.failure:
        if prepared.failure.status == Status.UNAVAILABLE:
            prepared.failure.data_class = DataClass.HISTORICAL
        return prepared.failure
    machine = prepared.machine
    fallback_days = prepared.fallback_days
    no_history_days = prepared.no_history_days
    try:
        secs = repo.status_seconds_by_status(machine, window)
    except Exception as exc:
        from .errors import describe_error, error_code
        return Result.error(f"Historical status data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE_HISTORY)
    if not secs:
        return Result.no_data("No history was recorded in that period.",
                              source=SOURCE_HISTORY, window=(window.start, window.end))
    by_state: dict = {}
    unknown_codes = {}
    for code, s in secs.items():
        st = map_status_code(code)
        by_state[st.value] = by_state.get(st.value, 0) + s
        if st == MachineState.UNKNOWN:
            unknown_codes[str(code)] = s
    data = {"machine_id": machine_id, "seconds_by_state": by_state,
            "seconds_by_status_code": {str(k): v for k, v in secs.items()},
            "unrecognised_codes": unknown_codes, "total_seconds": sum(secs.values())}
    res = Result.success(data, source=SOURCE_HISTORY, window=(window.start, window.end))
    if fallback_days:
        res.warnings.append(
            "FactoryDB materialized views were unavailable for " + ", ".join(
                d.isoformat() for d in fallback_days[:5]) +
            (f" (+{len(fallback_days) - 5} more; {len(fallback_days)} total)" if len(fallback_days) > 5 else "") +
            ". The assistant ran FactoryDB's CreateMachineView SELECT read-only over the historical source table.")
    elif len(machine_days_missing(repo, machine, window)) > 0:
        res.status = Status.PARTIAL
        res.is_final = False
        res.reason_code = "DAILY_VIEW_MISSING"
        res.message = "Some daily views are missing, so the breakdown covers only part of the period."
    if no_history_days:
        res.status = Status.PARTIAL
        res.is_final = False
        res.reason_code = "HISTORICAL_DATES_WITHOUT_RECORDS"
        res.warnings.append("No historical source rows were recorded within the requested bounds on " +
                            ", ".join(d.isoformat() for d in no_history_days[:5]) +
                            (f" (+{len(no_history_days) - 5} more; {len(no_history_days)} total)"
                             if len(no_history_days) > 5 else "") +
                            ". These dates are uncovered, not zero machine time.")
    return res


def machine_days_missing(repo, machine, window):
    if machine.history_type != 1:
        return []
    days = window.days()
    present = repo.existing_views(machine.machine_id, days)
    return [d for d in days if d not in present]


def _missing_views_result(repo, machine_id, window, missing_days):
    """Distinguish 'nothing was recorded', 'recorded but not materialised' and 'materialised elsewhere'."""
    from datetime import date as _date
    days = [d if isinstance(d, _date) else _date.fromisoformat(d) for d in missing_days]
    res = missing_views_failure(repo, machine_id, window, days, source=SOURCE_HISTORY)
    if res.status == Status.UNAVAILABLE:
        res.data_class = DataClass.HISTORICAL
    return res
