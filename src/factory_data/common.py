"""Shared preparation for historical calculations.

When a PostgreSQL repository has the source-backed fallback, absent daily views
are evaluated through FactoryDB's own CreateMachineView SELECT. Repositories that
cannot provide that fallback retain explicit unavailable/no-data results.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .machine_config import MachineConfig
from .results import DataClass, Result
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE_VIEWS = "factory:daily materialized views"


def _summarize_days(days, limit=5) -> str:
    """Show a few dates and the total instead of flooding large-range errors."""
    values = sorted({d.isoformat() if hasattr(d, "isoformat") else str(d) for d in days})
    examples = ", ".join(values[:limit])
    remaining = len(values) - min(len(values), limit)
    suffix = f" (+{remaining} more; {len(values)} total)" if remaining else f" ({len(values)} total)"
    return examples + suffix


@dataclass
class Prepared:
    machine: Optional[MachineConfig] = None
    existing_view_days: List = field(default_factory=list)
    missing_days: List = field(default_factory=list)
    fallback_days: List = field(default_factory=list)
    no_history_days: List = field(default_factory=list)
    failure: Optional[Result] = None


def missing_views_failure(repo, machine_id: str, window: TimeWindow, missing, *, source: str = SOURCE_VIEWS) -> Result:
    """The single place that explains why NO daily view could be read for a window.

    Three distinct conditions are never conflated (none is ever returned as zero):
    * no history rows either                      -> NO_DATA
    * the view exists but in a schema that is not on the search_path -> UNAVAILABLE / DAILY_VIEW_SCHEMA_MISMATCH
    * history exists and the view exists nowhere   -> UNAVAILABLE / DAILY_VIEW_NOT_MATERIALISED
      (FactoryDB creates daily views only through its CalculateOee job, for today, tomorrow and - when
      RefreshViewsFrom/RefreshGivenViews are set - the days since its last run; it never back-fills.)
    This diagnosis is used only when the repository does not implement the verified raw SELECT fallback.
    """
    win = (window.start, window.end)
    missing = list(missing)
    if not repo.history_rows_exist(machine_id, window):
        return Result.no_data("No history was recorded in that period.", source=source, window=win)
    elsewhere = {}
    locator = getattr(repo, "view_locations", None)
    if locator is None:
        return Result.unavailable(
            "History exists, but this repository cannot determine whether the daily report views exist outside "
            "the active search_path. The assistant cannot safely classify the views as unmaterialized.",
            reason_code="DAILY_VIEW_LOCATION_UNAVAILABLE", source=source, window=win)
    try:
        elsewhere = {d: s for d, s in locator(machine_id, missing).items() if s}
    except Exception:
        return Result.unavailable(
            "History exists, but the view location cannot be determined because PostgreSQL catalog inspection failed. "
            "The view location is unknown; no other data source was substituted.",
            reason_code="DAILY_VIEW_LOCATION_UNAVAILABLE", source=source, window=win)
    days_txt = _summarize_days(missing)
    if elsewhere:
        examples = sorted(elsewhere.items())[:3]
        where = "; ".join(f"{d.isoformat()} in schema {', '.join(s)}" for d, s in examples)
        if len(elsewhere) > len(examples):
            where += f"; and {len(elsewhere) - len(examples)} more affected dates"
        return Result.unavailable(
            "History exists for this period and FactoryDB's daily report views exist, but not in a schema this "
            "connection can read without qualification (" + where + "). Check the search_path / schema of the "
            "FactoryDB connection, so they were not read.",
            reason_code="DAILY_VIEW_SCHEMA_MISMATCH", source=source, window=win)
    return Result.unavailable(
        "History exists for this period but FactoryDB's daily report views have not been created for: " + days_txt +
        ". CalculateOee owns configured historical refresh; this app is read-only with no verified raw-history "
        "substitute. No result.",
        reason_code="DAILY_VIEW_NOT_MATERIALISED", source=source, window=win)


def prepare(repo, machine_id: str, window: TimeWindow, *, needs_views: bool = True,
            allow_missing_views: bool = False) -> Prepared:
    if not machine_id or not str(machine_id).strip():
        return Prepared(failure=Result.invalid("A machine id is required.",
                                               reason_code="MACHINE_ID_REQUIRED"))
    try:
        machine = repo.get_machine(machine_id)
    except Exception as exc:
        return Prepared(failure=Result.error(
            f"Machine configuration could not be read: {describe_error(exc)}",
            reason_code=error_code(exc), source="factory:devicesettings"))
    if machine is None:
        return Prepared(failure=Result.invalid(
            f"Machine '{machine_id}' is not configured in FactoryDB.", reason_code="UNKNOWN_MACHINE"))
    if not needs_views or machine.history_type != 1:
        return Prepared(machine=machine)
    days = window.days()
    def source_fallback(missing):
        if not getattr(repo, "supports_source_daily_view_fallback", False):
            return None
        try:
            if not repo.history_rows_exist(machine_id, window):
                return Prepared(machine=machine, failure=Result.no_data(
                    "No history was recorded in that period.", source=SOURCE_VIEWS,
                    window=(window.start, window.end)))
        except Exception as exc:
            return Prepared(machine=machine, failure=Result.error(
                f"Historical source availability could not be checked: {describe_error(exc)}",
                reason_code=error_code(exc), source="factory:machinerealtimehistory"))
        no_history_days = []
        coverage = getattr(repo, "history_days_with_rows", None)
        if coverage is not None:
            try:
                observed = set(coverage(machine_id, window))
                # A requested day that has not begun yet (on the database clock) cannot have records: it is not
                # an uncovered historical date. Without a database clock every day is checked, as before.
                today = None
                if hasattr(repo, "server_now"):
                    try:
                        today = repo.server_now().date()
                    except Exception:
                        today = None
                no_history_days = [day for day in window.coverage_days()
                                   if day not in observed and (today is None or day <= today)]
            except Exception as exc:
                return Prepared(machine=machine, failure=Result.error(
                    f"Historical date coverage could not be checked: {describe_error(exc)}",
                    reason_code=error_code(exc), source="factory:machinerealtimehistory"))
        return Prepared(machine=machine, existing_view_days=list(present), fallback_days=list(missing),
                        no_history_days=no_history_days)

    present = []
    try:
        present = repo.existing_views(machine_id, days)
        missing = [d for d in days if d not in present]
        if missing:
            fallback = source_fallback(missing)
            if fallback is not None:
                return fallback
        if len(missing) == len(days):
            failure = missing_views_failure(repo, machine_id, window, missing)
            if not allow_missing_views or failure.reason_code not in {
                    "DAILY_VIEW_NOT_MATERIALISED", "DAILY_VIEW_SCHEMA_MISMATCH"}:
                return Prepared(machine=machine, failure=failure)
            return Prepared(machine=machine, missing_days=missing)
    except Exception as exc:
        fallback = source_fallback(days)
        if fallback is not None:
            return fallback
        return Prepared(machine=machine, failure=Result.error(
            f"Source objects could not be checked: {describe_error(exc)}",
            reason_code=error_code(exc), source=SOURCE_VIEWS))
    return Prepared(machine=machine, existing_view_days=list(present), missing_days=missing)


def finish(result: Result, prepared: Prepared, window: TimeWindow) -> Result:
    """Annotate source-equivalent history evaluation without marking complete data partial."""
    from .results import Status
    result.window_start, result.window_end = window.start, window.end
    if len(window.days()) > 1 and result.status in (Status.SUCCESS, Status.PARTIAL):
        result.warnings.append("The period crosses midnight: FactoryDB daily views include the record stamped exactly "
                               "at the next midnight, so that one sample interval is counted in both days.")
    if prepared.missing_days and result.status == Status.SUCCESS:
        result.status = Status.PARTIAL
        result.is_final = False
        result.reason_code = "DAILY_VIEW_MISSING"
        result.warnings.append("Daily views are missing for " + _summarize_days(prepared.missing_days) +
                               ". The result covers only the periods that have views.")
        result.message = result.message or "The result is incomplete because source views are missing."
    if prepared.fallback_days and result.status in (Status.SUCCESS, Status.PARTIAL):
        result.warnings.append(
            "FactoryDB materialized views were unavailable for " + _summarize_days(prepared.fallback_days) +
            ". The assistant ran the supplied FactoryDB CreateMachineView SELECT read-only against "
            "machinerealtimehistory for the requested dates; no manufacturing objects were written.")
    if prepared.no_history_days and result.status in (Status.SUCCESS, Status.PARTIAL):
        result.status = Status.PARTIAL
        result.is_final = False
        result.reason_code = result.reason_code or "HISTORICAL_DATES_WITHOUT_RECORDS"
        result.warnings.append(
            "No machinerealtimehistory records were found within the requested bounds on " +
            _summarize_days(prepared.no_history_days) +
            ". Those dates are uncovered, not zero production or downtime; the result includes observed dates only.")
        result.message = result.message or "The result is partial because some requested dates have no recorded data."
    return result


def clean_ratio(num: float, den: float) -> float:
    """FactoryDB's NaN/Infinity -> 0 convention (Utility.cs OEE block)."""
    try:
        v = num / den
    except ZeroDivisionError:
        return 0.0
    return 0.0 if (math.isnan(v) or math.isinf(v)) else v
