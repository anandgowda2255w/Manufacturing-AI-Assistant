"""Production-order progress and ERP order context (P2 Day 6, Tasks 1, 3, 4).

Existing FactoryDB application path reused (verified): the ERP file is imported into
``productioninfile`` (CalculateOee ReadErpFile -> DBConnection.InsertERPNewRows),
execution is recorded in ``productionoutfile`` (ProductionFileController), and
``workcentre`` links a work-centre code to a machine. This is a FILE exchange; there
is no direct SAP API integration.

Verified execution status (productionoutfile.sctstatus):
0 Not Started, 1 In Progress, 2 Completed, 3 Aborted, 4 Hold.

Quantities (verified column names): planned = ``sapproductionorderquatity``
(input); actual produced = ``sctpartoutputproductionqty`` and rejected =
``sctrejectionqty`` (output). The planned-setup value ``sapsetuptime`` has an
unverified unit and is returned raw.

Authorization note (P3): unassigned input rows (``assigned = false``) have no
machine/work-centre anchor in FactoryDB; this module only returns data, and per-user
filtering must be applied by the P3 authorization layer.
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

from .results import Result
from .errors import describe_error, error_code
from .window import TimeWindow
import logging

_log = logging.getLogger(__name__)

SOURCE = "factory:productioninfile, productionoutfile, workcentre"
OUTPUT_SOURCE = "factory:productionoutfile, workcentre"
STATUS_LABELS = {0: "Not Started", 1: "In Progress", 2: "Completed", 3: "Aborted", 4: "Hold"}
OUTPUT_DATE_BASES = {"planned_date", "execution_start", "execution_finish", "record_period"}
#: Default for chatbot production-record requests that name no date axis: a record belongs to the period
#: of its execution start, else its execution finish, else its planned date. The explicit axes stay available.
DEFAULT_OUTPUT_DATE_BASIS = "record_period"


def _num(v) -> Optional[float]:
    if v is None or str(v).strip() in ("", "-", "NA"):
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _is_imported_header_row(row: Dict[str, Any]) -> bool:
    """Recognize the specifically evidenced CSV header imported as data."""
    order = str(row.get("sapproductionorder") or "").strip().casefold()
    quantity = str(row.get("sapproductionorderquatity") or "").strip().casefold()
    return order == "production order" and quantity == "production order quatity"


def _unset_time(value):
    """FactoryDB writes .NET DateTime.MinValue (0001-01-01) for 'not started/finished yet'
    (ProductionFileController task creation) and its UI shows it as empty (ProductionFile.cs)."""
    return None if value is not None and getattr(value, "year", None) == 1 else value


def _task(row: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(row, sctstartexecution=_unset_time(row.get("sctstartexecution")),
               sctfinishexecution=_unset_time(row.get("sctfinishexecution")),
               sctplandate=_unset_time(row.get("sctplandate")))
    planned = _num(row.get("sapproductionorderquatity"))
    produced = _num(row.get("sctpartoutputproductionqty"))
    rejected = _num(row.get("sctrejectionqty"))
    status = row.get("sctstatus")
    issues: List[str] = []
    if status is None or int(status) not in STATUS_LABELS:
        issues.append("UNKNOWN_STATUS")
    start, finish = row.get("sctstartexecution"), row.get("sctfinishexecution")
    if start and finish and finish < start:
        issues.append("FINISH_BEFORE_START")
    if status == 2 and not finish:
        issues.append("COMPLETED_WITHOUT_FINISH_TIME")
    if status == 1 and finish:
        issues.append("IN_PROGRESS_WITH_FINISH_TIME")
    if status == 0 and start:
        issues.append("NOT_STARTED_WITH_START_TIME")
    if status == 2 and produced is None:
        issues.append("COMPLETED_WITHOUT_PRODUCED_QUANTITY")
    if produced is not None and rejected is not None and rejected > produced:
        issues.append("REJECTED_EXCEEDS_PRODUCED")
    if planned is None and row.get("sapproductionorderquatity") not in (None, ""):
        issues.append("PLANNED_QUANTITY_NOT_NUMERIC")
    if row.get("closed") and status in (1, 4):
        issues.append("CLOSED_ORDER_STILL_ACTIVE")
    if row.get("machine_id") is None:
        issues.append("WORK_CENTRE_NOT_MAPPED_TO_MACHINE")
    ratio = None if not planned or produced is None else round(produced / planned, 4)
    return {
        # ``pocode`` identifies the FactoryDB execution row. ``picode`` is the
        # ERP input-row key and is not a task identifier when that relation is
        # unavailable.
        "task_id": row.get("pocode"), "output_id": row.get("pocode"),
        "input_row_id": row.get("picode"),
        "order": row.get("sapproductionorder"), "material_code": row.get("sapfinishmaterialcode"),
        "material_description": row.get("sapfinishmaterialdescription"),
        "operation_sequence": row.get("sapoperationsequenceno"),
        "operation_text": row.get("sapoperataiontext"),
        "machine_id": row.get("machine_id"),
        "new_rework_raw": row.get("sctnewrework"),
        "work_centre": row.get("sctworkcentercode"),
        "work_centre_name": row.get("workcentre_name"),
        "status_code": status, "status": STATUS_LABELS.get(status) if status is not None else None,
        "planned_quantity": planned, "produced_quantity": produced,
        "planned_date": row.get("sctplandate").isoformat() if row.get("sctplandate") else None,
        "completion_ratio": ratio, "over_produced": bool(planned and produced and produced > planned),
        "task_rejected_quantity": rejected, "rejection_reason": row.get("sctrejectionreason"),
        "start": start.isoformat() if start else None,
        "finish": finish.isoformat() if finish else None,
        # U-11: three DIFFERENT concepts, never merged. ``planned_setup_raw`` = ERP planned setup (unit unverified, no
        # variance is calculated); ``execution_setup_raw`` = setup time recorded by FactoryDB; ``erp_order_status_raw`` = the ERP's
        # own order status (its meaning is not verified); ``status`` above = FactoryDB EXECUTION status. An active order does
        # not prove that the machine is running.
        "planned_setup_raw": row.get("sapsetuptime"), "execution_setup_raw": row.get("sctsetuptime"),
        "erp_order_status_raw": row.get("saporderstatus"),
        "erp_planned_cycle_time_raw": row.get("sapcycletime"),
        "exported": row.get("exported"),
        "assigned": row.get("assigned"), "closed": row.get("closed"),
        "issues": issues,
    }


def _unknown_machines(repo, machine_ids: List[str]) -> List[str]:
    """Ids with no devicesettings row - what ``repo.get_machine(mid) is None`` answers per id - read in ONE statement
    (every devicesettings row, enabled or not) instead of one lookup per machine (37 sequential lookups took ~2 s
    of a fleet order-progress request, 2026-11-12). Falls back to per-id lookups if the catalogue is unavailable."""
    if len(machine_ids) > 1:
        try:
            known = {m.machine_id for m in repo.list_machines(include_disabled=True)}
            return [mid for mid in machine_ids if mid not in known]
        except Exception:
            _log.warning("Machine catalogue lookup failed; checking machines one by one", exc_info=True)
    return [mid for mid in machine_ids if repo.get_machine(mid) is None]


def get_order_progress(repo, *, order: Optional[str] = None, machine_id: Optional[str] = None,
                       machine_ids: Optional[List[str]] = None, status: Optional[int] = None,
                       window: Optional[TimeWindow] = None,
                       limit: int = 50, tasks_only: bool = False,
                       start_date: Optional[str] = None, end_date: Optional[str] = None,
                       date_basis: Optional[str] = None, order_by: Optional[str] = None) -> Result:
    if status is not None and status not in STATUS_LABELS:
        return Result.invalid(f"Order status must be one of {sorted(STATUS_LABELS)}.",
                              reason_code="INVALID_ORDER_STATUS")
    if machine_id is not None and repo.get_machine(machine_id) is None:
        return Result.invalid(f"Machine '{machine_id}' is not configured in FactoryDB.",
                              reason_code="UNKNOWN_MACHINE")
    if machine_ids is not None:
        unknown = _unknown_machines(repo, machine_ids)
        if unknown:
            return Result.invalid("One or more machines are not configured in FactoryDB.",
                                  reason_code="UNKNOWN_MACHINE")
    if tasks_only and order is not None:
        return Result.invalid("ERP order identifiers cannot be resolved without FactoryDB's productioninfile relation.",
                              reason_code="ERP_ORDER_SOURCE_UNAVAILABLE")
    if start_date and window is None and date_basis not in OUTPUT_DATE_BASES:
        return Result.invalid("Choose planned_date, execution_start, or execution_finish for the production-task date filter.",
                              reason_code="ORDER_DATE_BASIS_REQUIRED")
    filters = {"order": order, "machine_id": machine_id, "machine_ids": machine_ids,
               "status": status, "window": window,
               "limit": limit, "tasks_only": tasks_only,
               "start_date": start_date, "end_date": end_date, "date_basis": date_basis,
               "order_by": order_by if order_by == "execution_start" else None}
    try:
        # Ask for one extra row so a full page can be distinguished from an
        # exactly-full result. The repository applies the same bounded cap.
        requested_limit = max(1, min(int(limit), 1000))
        rows = repo.order_rows({k: v for k, v in filters.items() if v is not None} | {"limit": requested_limit + 1})
        missing = repo.order_missing_columns() if hasattr(repo, "order_missing_columns") else []
        input_only = []
        # input-only ERP rows have no verified machine assignment, so they
        # must never be used as a fallback for a caller authorized to a
        # particular machine set.
        if (not rows and order is not None and machine_id is None and machine_ids is None and status is None
                and start_date is None and end_date is None):
            input_only = repo.order_rows({"order": order, "input_only": True})
    except Exception as exc:
        return Result.error(f"Order data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)

    warnings: List[str] = []
    if tasks_only and "productioninfile (table missing)" in missing:
        warnings.append("ERP order names and planned quantities are unavailable because productioninfile is absent; task rows below come only from FactoryDB execution records and work-centre mappings.")
    if missing:
        warnings.append("These expected ERP columns do not exist in the deployed schema and were "
                        "returned empty: " + ", ".join(missing))
    if not rows:
        if input_only:
            header_count = sum(1 for row in input_only if _is_imported_header_row(row))
            input_only = [row for row in input_only if not _is_imported_header_row(row)]
            if not input_only:
                header_warning = ([f"Excluded {header_count} imported ERP header row(s) from task results; source records were not changed."]
                                  if header_count else [])
                return Result.no_data(
                    "No valid production order or task matches those criteria; imported header rows were excluded.",
                    source=SOURCE, warnings=header_warning)
            data = {"order": order, "tasks": [], "execution": "no execution records",
                    "planned_quantity": _num(input_only[0].get("sapproductionorderquatity")),
                    "input_rows": len(input_only)}
            return Result.success(data, source=SOURCE, warnings=warnings + [
                "The order exists in the imported ERP data but has no execution records yet."],
                window=(window.start, window.end) if window else None)
        if start_date and end_date:
            when = f"on {start_date}" if start_date == end_date else f"between {start_date} and {end_date}"
            axis = {"planned_date": "planned date", "execution_start": "execution start",
                    "execution_finish": "execution finish"}.get(
                        date_basis, "execution start, else finish, else planned date")
            recorded = ""
            scope_ids = machine_ids or ([machine_id] if machine_id else None)
            if scope_ids and hasattr(repo, "task_period_bounds"):
                try:
                    bounds = repo.task_period_bounds(scope_ids)
                    recorded = (f" Its recorded tasks run from {bounds[0].date().isoformat()} to "
                                f"{bounds[1].date().isoformat()}." if bounds
                                else " No dated task is recorded for it at all.")
                except Exception:
                    recorded = ""
            return Result.no_data(f"FactoryDB holds no production order or task for this selection {when} "
                                  f"(tasks are dated by {axis}).{recorded}", source=SOURCE)
        return Result.no_data("No production order or task matches those criteria.",
                              source=SOURCE)
    # one row more than the limit was asked for: when it came back, more rows match than are shown - decided
    # before header rows are dropped, or a dropped header row would make a cut-off list look complete
    more_available = len(rows) > requested_limit
    imported_headers = sum(1 for row in rows if _is_imported_header_row(row))
    rows = [row for row in rows if not _is_imported_header_row(row)]
    retrieved_valid_rows = len(rows)
    if imported_headers:
        warnings.append(f"Excluded {imported_headers} imported ERP header row(s) from task results; source records were not changed.")
    truncated = retrieved_valid_rows > requested_limit or more_available
    rows = rows[:requested_limit]
    if not rows:
        return Result.no_data("No valid production order or task matches those criteria; imported header rows were excluded.",
                              source=SOURCE, warnings=warnings)
    tasks = [_task(r) for r in rows]
    n_issue = sum(1 for t in tasks if t["issues"])
    if n_issue:
        warnings.append(f"{n_issue} task(s) have inconsistent source data; see each task's issues.")
    order_keys = [t["order"] for t in tasks if t["order"] not in (None, "")]
    if len(order_keys) != len(set(order_keys)):
        warnings.append("Some ERP production orders occur on multiple input rows/operations. Planned values are shown "
                        "per joined execution row; FactoryDB's authoritative order-level aggregation rule is not "
                        "established, so they are not summed or deduplicated.")
    unique_order_count = len({t["order"] for t in tasks if t["order"] not in (None, "")})
    data = {
        "tasks": tasks, "task_count": len(tasks), "retrieved_task_count": retrieved_valid_rows,
        "displayed_task_count": len(tasks),
        "unique_order_count_in_returned_rows": unique_order_count,
        "total_matching_lower_bound": retrieved_valid_rows,
        "total_matching_task_count": None if truncated else retrieved_valid_rows,
        "imported_header_rows_excluded": imported_headers,
        "filters": {"order": order, "machine_id": machine_id, "status": status,
                    "start_date": start_date, "end_date": end_date, "date_basis": date_basis},
        "truncated": truncated,
        "aggregation_note": "Rows join productionoutfile.picode to productioninfile.picode. Planned quantity is the "
                            "imported value for that input row; no order-level sum/max rule is established.",
        "note": "Task rejected quantities come from ERP execution records and are never added to "
                "the machine rejection totals.",
    }
    if order_by == "execution_start" or tasks_only:
        data["chronology_note"] = ("Ordered by each task's FactoryDB execution start time, most recent first; FactoryDB "
                                   "records no order-creation date, and tasks that have not started have no start "
                                   "time and are listed last.")
    return Result.success(data, source=SOURCE, warnings=warnings,
                          window=(window.start, window.end) if window else None)


def get_production_output(repo, *, machine_ids: List[str], start_date: Optional[str] = None,
                          end_date: Optional[str] = None, date_basis: Optional[str] = None,
                          status: Optional[int] = None, limit: int = 100) -> Result:
    """Return actual production-output records, independently of ERP input orders.

    FactoryDB status labels are from its `getTaskStatus` UI mapping. Quantities
    are sums of recorded output and rejection fields only; this does not infer
    planned quantities or order creation dates.
    """
    if not machine_ids:
        return Result.invalid("An authorized machine scope is required for production-output lookup.",
                              reason_code="NO_AUTHORIZED_MACHINES")
    if bool(start_date) != bool(end_date):
        return Result.invalid("Provide both start_date and end_date for production-output filtering.",
                              reason_code="INVALID_PERIOD")
    if start_date:
        if date_basis not in OUTPUT_DATE_BASES:
            return Result.invalid("date_basis must be planned_date, execution_start, execution_finish or record_period.",
                                  reason_code="OUTPUT_DATE_BASIS_REQUIRED")
        try:
            start = date.fromisoformat(str(start_date)[:10])
            end = date.fromisoformat(str(end_date)[:10])
        except (TypeError, ValueError):
            return Result.invalid("Production-output dates must be valid ISO calendar dates (YYYY-MM-DD).",
                                  reason_code="INVALID_PERIOD")
        if end < start:
            return Result.invalid("The production-output end date precedes its start date.",
                                  reason_code="INVALID_PERIOD")
    elif date_basis is not None and date_basis not in OUTPUT_DATE_BASES:
        return Result.invalid("date_basis must be planned_date, execution_start, execution_finish or record_period.",
                              reason_code="INVALID_DATE_BASIS")
    if status is not None and (isinstance(status, bool) or status not in STATUS_LABELS):
        return Result.invalid(f"FactoryDB task status must be one of {sorted(STATUS_LABELS)}.",
                              reason_code="INVALID_ORDER_STATUS")
    requested_limit = max(1, min(int(limit), 1000))
    try:
        rows = repo.production_output_rows({
            "machine_ids": list(dict.fromkeys(machine_ids)), "start_date": start_date,
            "end_date": end_date, "date_basis": date_basis, "status": status, "limit": requested_limit + 1,
        })
    except Exception as exc:
        return Result.error(f"FactoryDB production-output data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=OUTPUT_SOURCE)
    if not rows:
        return Result.no_data("No FactoryDB production-output records match those authorized machines and filters.",
                              source=OUTPUT_SOURCE)
    retrieved_record_count = len(rows)
    truncated = retrieved_record_count > requested_limit
    rows = rows[:requested_limit]
    records = []
    for row in rows:
        code = row.get("sctstatus")
        try:
            label = STATUS_LABELS.get(int(code)) if code is not None else None
        except (TypeError, ValueError):
            label = None
        records.append({
            "output_record_id": row.get("pocode"),
            "input_reference": row.get("picode"),  # reference only; not an order identifier without productioninfile
            "machine_id": row.get("machine_id"), "machine_name": row.get("machine_name"),
            "workcentre_code": row.get("workcentre_code"),
            "workcentre_name": row.get("workcentre_name"),
            "workcentre_description": row.get("workcentre_description"),
            "workcentre_type": row.get("workcentre_type"),
            "planned_date": row.get("sctplandate").isoformat() if row.get("sctplandate") else None,
            "execution_start": row.get("sctstartexecution").isoformat() if row.get("sctstartexecution") else None,
            "execution_finish": row.get("sctfinishexecution").isoformat() if row.get("sctfinishexecution") else None,
            "output_quantity": int(row["sctpartoutputproductionqty"]),
            "rejection_quantity": int(row["sctrejectionqty"]),
            "status_code": code, "status": label,
        })
    data = {
        "record_count": len(records), "retrieved_record_count": retrieved_record_count,
        "displayed_record_count": len(records),
        "matching_record_count_lower_bound": retrieved_record_count,
        "total_matching_record_count": None if truncated else retrieved_record_count,
        "total_recorded_output": sum(r["output_quantity"] for r in records),
        "total_recorded_rejections": sum(r["rejection_quantity"] for r in records),
        "records": records,
        "filters": {"machine_ids": list(dict.fromkeys(machine_ids)), "start_date": start_date,
                    "end_date": end_date, "date_basis": date_basis, "status": status},
        "truncated": truncated, "result_limit": requested_limit,
        "totals_scope": "displayed_records",
        "limitations": ["Records are FactoryDB execution outputs, not imported ERP order headers.",
                        "Planned quantities and order-creation timestamps are unavailable."],
    }
    return Result.success(data, source=OUTPUT_SOURCE)
