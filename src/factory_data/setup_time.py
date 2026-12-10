"""Setup time (P2 Day 5, Tasks 1-2).

Three DIFFERENT quantities, never merged or substituted for each other:

actual_setup_seconds   machine time recorded as setup: status '12' with downtime code '2'
                       times the sample frequency (DBConnection.GetTotalDowntimeWithCode(..,"2")).
setup_event_count      number of separate setup episodes (DBConnection.GetNumberOfSetups,
                       a gap-and-island count over the same rows). FactoryDB calls it only from
                       the customer-specific report; whether it is the general rule is
                       UNRESOLVED U-06.
planned_setup          ``productioninfile.sapsetuptime`` from the ERP file. Its UNIT is not
                       verified, so MFGAI returns the raw value and no planned-vs-actual
                       comparison.

A planned ERP value is never presented as elapsed setup time.
"""
from __future__ import annotations

from typing import List, Optional

from .common import finish, prepare
from .results import Result
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:daily views (status 12, commondowntime '2')"
SETUP_CODE = "2"


def get_setup_time(repo, machine_id: str, window: TimeWindow, *,
                   order: Optional[str] = None) -> Result:
    prep = prepare(repo, machine_id, window)
    if prep.failure:
        return prep.failure
    m = prep.machine
    warnings: List[str] = []
    try:
        if hasattr(repo, "machine_history_rows_exist"):
            # Do not aggregate every status just to distinguish no source rows
            # from a genuine zero setup result. This source-existence probe is
            # index-bounded; the setup duration query below applies FactoryDB's
            # status-12 / code-2 rule.
            has_history = repo.machine_history_rows_exist(m, window)
        elif m.history_type == 1:
            has_history = repo.history_rows_exist(machine_id, window)
        else:
            diag = repo.status_seconds_by_status(m, window)
            has_history = bool(diag)
        if not has_history:
            return Result.no_data("No history was recorded for that machine and period.",
                                  source=SOURCE, window=(window.start, window.end))
        actual = repo.downtime_seconds_for_code(m, window, SETUP_CODE, history_type=m.history_type)
        events = repo.setup_episode_count(m, window) if m.history_type == 1 else None
        planned = None
        if order:
            planned = [
                {"order": r.get("sapproductionorder"), "task_id": r.get("picode"),
                 "planned_setup_raw": r.get("sapsetuptime"),
                 "execution_setup_raw": r.get("sctsetuptime")}
                for r in repo.order_rows({"order": order, "machine_id": machine_id})]
    except Exception as exc:
        return Result.error(f"Setup data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)
    count_status = {"status": "AVAILABLE", "reason_code": None}
    if events is None:
        count_status = {"status": "UNSUPPORTED", "reason_code": "UNSUPPORTED_HISTORY_TYPE",
                        "detail": "FactoryDB's setup-count logic needs the daily views of history type 1; this raw-data "
                                  "(history type 2) machine has none, so no count is invented."}
        warnings.append("Setup-event counting is defined by FactoryDB only for daily-view (history "
                        "type 1) machines; the count is UNSUPPORTED for this machine.")
    if m.history_type == 2:
        warnings.append("History type 2 machine: setup seconds use the raw-data macro value.")
    data = {
        "machine_id": machine_id, "machine_name": m.machine_name,
        "actual_setup_seconds": actual,
        "setup_event_count": events,
        "setup_event_count_status": count_status,
        "planned_setup": planned,
        "planned_setup_note": "Planned values come from the ERP file (sapsetuptime); their unit is "
                              "unverified, so no planned-vs-actual comparison is made."
                              if order else None,
        "definitions": {"actual_setup_seconds": "status 12 with downtime code 2 x sample frequency",
                        "setup_event_count": "number of separate setup episodes",
                        "planned_setup": "ERP planned value, not elapsed time"},
    }
    if order and not planned:
        warnings.append(f"No ERP task matches order '{order}' for this machine.")
    return finish(Result.success(data, source=SOURCE, warnings=warnings,
                                 window=(window.start, window.end)), prep, window)
