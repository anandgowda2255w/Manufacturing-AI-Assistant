"""FactoryDB PartCountQuery screen calculation adapter.

The supplied C# controller and Vue transformation establish the calculation,
but this package has no verified PostgreSQL adapter for its daily-view source.
"""
from __future__ import annotations

import re
import logging
import os
import time
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .errors import SourceRangeNeedsDailyViews, SourceTimeout



METHOD = "factory_data_production_screen"
METHOD_LABEL = "FactoryDB Production screen"
_UNAVAILABLE = "FactoryDB Production-screen data is temporarily unavailable."
_LOG = logging.getLogger(__name__)


def _keyed(row):
    return {str(k).casefold(): v for k, v in row.items()} if isinstance(row, dict) else {}


def _number(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return int(number) if number == number.to_integral_value() else float(number)


def _screen_parse_int(value):
    """Match JavaScript parseInt used by PartCountQuery.vue for counters/times."""
    match = re.match(r"\s*([+-]?\d+)", str(value)) if value is not None else None
    return int(match.group(1)) if match else None


def _screen_duration_seconds(value):
    """Port shared/utils.js::hmsStringToSeconds, including its day-dot form."""
    if not value:
        return 0
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    if isinstance(value, (int, float, Decimal)):
        return int(value)
    parts = str(value).split(":")
    if len(parts) != 3:
        return 0
    first = parts[0]
    if "." in first:
        first_parts = first.split(".")
        first_a = _screen_parse_int(first_parts[0]) or 0
        first_b = _screen_parse_int(first_parts[1]) or 0
        minute = _screen_parse_int(parts[1]) or 0
        second = _screen_parse_int(parts[2].split(".")[0]) or 0
        return 3600 * first_a + 3600 * first_b + 60 * minute + second
    hour = _screen_parse_int(first) or 0
    minute = _screen_parse_int(parts[1]) or 0
    second = _screen_parse_int(parts[2].split(".")[0]) or 0
    return 3600 * hour + 60 * minute + second


def _rows_from_response(payload):
    """Reproduce PartCountQuery.vue's counter-increase transformation for one day.

    FactoryDB returns one array per shift with a metadata trailer. The Vue screen
    flattens those arrays and increments its displayed partcount only when the
    next row's raw ``tpct`` is greater than the current row's value. The count
    resets when the next row changes shift. ``tpctcount`` is not the value the
    screen displays, so it is deliberately not used here.
    """
    if not isinstance(payload, list):
        raise ValueError("Unexpected PartCount response")
    combined = []
    has_source_rows = False
    for shift_table in payload:
        if not isinstance(shift_table, list):
            raise ValueError("Unexpected PartCount shift response")
        trailer = next((r for r in reversed(shift_table)
                        if isinstance(r, dict) and "shiftname" in _keyed(r)), {})
        shift = _keyed(trailer).get("shiftname")
        for row in shift_table:
            item = _keyed(row)
            if "machineid" in item:
                has_source_rows = True
            combined.append({**item, "shift": shift})

    # Port of PartCountQuery.vue::computePartCountQuery. It aggregates the
    # equal-counter interval before a strict increase into one produced-part
    # row, accumulating run/other/duration values, and resets count on shift.
    final_rows = []
    partcount = 0
    temp_shift = ""
    start_time = combined[0].get("starttime") if combined else None
    running_time = other_time = duration = 0
    same_counter = False
    for index, current in enumerate(combined[:-1]):
        following = combined[index + 1]
        if temp_shift != following.get("shift"):
            partcount = 0
            temp_shift = following.get("shift")
        current_counter = _screen_parse_int(current.get("tpct"))
        next_counter = _screen_parse_int(following.get("tpct"))
        increased = current_counter is not None and next_counter is not None and next_counter > current_counter

        if current.get("runningtime"):
            running_time += _screen_parse_int(current["runningtime"]) or 0
        if current.get("othertime"):
            other_time += _screen_parse_int(current["othertime"]) or 0
        if current.get("duratin"):
            duration += _screen_duration_seconds(current["duratin"])

        if increased:
            partcount += 1
            final_rows.append({
                "machine_id": current.get("machineid"),
                "machine_name": current.get("machinename"),
                "program": current.get("mainprogramname"),
                "product_id": current.get("productid"),
                "work_order_id": current.get("workorderid"),
                "standard_cycle_time": current.get("stdcycletime"),
                "partcount": partcount,
                # the machine's part counter after this part (FactoryDB tpct); a step > 1 shows a counter jump
                "part_counter": next_counter,
                "start_time": start_time if same_counter else current.get("starttime"),
                "end_time": following.get("starttime"),
                "duration": duration,
                "running_time": running_time,
                "other_time": other_time,
                "shift": following.get("shift"),
            })
            same_counter = False
            running_time = other_time = duration = 0
        else:
            if not same_counter:
                start_time = current.get("starttime")
            same_counter = True
    return final_rows, has_source_rows


# Calendar days per batched statement. Each batch evaluates the inline daily view for
# these days plus the 5-day counter look-back (~0.6 s per machine-day measured on HMC-2),
# which keeps one statement well inside the default 30 s statement timeout.
# 7 days: a 14-day batch hit the 30 s statement timeout with a cold cache (2026-11-05, HMC-2 March 2025,
# sqlstate 57014). Batches are exact per shift, so a smaller batch changes cost per statement, not results.
BATCH_DAYS = 7
COUNTER_LOOKBACK = timedelta(days=5)
# Without materialized views each machine-day costs ~0.6 s inline; past this many view-less
# days a machine is reported UNAVAILABLE (with the reason) instead of running for minutes.
DEFAULT_MAX_FALLBACK_DAYS = 62


def max_fallback_days() -> int:
    raw = os.environ.get("MFGAI_MAX_PRODUCTION_SCREEN_FALLBACK_DAYS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_MAX_FALLBACK_DAYS


def _reference_now(repo):
    """The database clock when the repository exposes it (FactoryDB timestamps are written against it), else local."""
    from datetime import datetime
    try:
        return repo.server_now() if hasattr(repo, "server_now") else datetime.now()
    except Exception:
        return datetime.now()


def classify_shift(shift_start, shift_end, has_rows, now, first_record=None):
    """Coverage state of one configured shift occurrence.

    SUCCESS                   source rows exist (the shift may still be in progress)
    NOT_STARTED               the shift starts after ``now``: nothing can be recorded yet, never a gap
    OUTSIDE_RECORDED_HISTORY  the shift ended before the machine's first record: not a gap in its history
    NO_DATA                   the shift ran inside the recorded history but has no rows: a genuine gap
    """
    if has_rows:
        return "SUCCESS"
    if now is not None and shift_start > now:
        return "NOT_STARTED"
    if first_record is not None and shift_end < first_record:
        return "OUTSIDE_RECORDED_HISTORY"
    return "NO_DATA"


def shift_specs(day_windows):
    """[((day, shift_id, shift_start), spec)] - the first shift of each day carries the 5-day look-back."""
    specs = []
    for day, shift_windows in day_windows:
        for shift in shift_windows:
            specs.append(((day, shift.shift_id, shift.start), {
                "window": shift.window(), "shift_end": shift.end,
                "counter_lookback_start": (shift.start - COUNTER_LOOKBACK
                                           if shift.shift_id == shift_windows[0].shift_id else None)}))
    return specs


def _fetch_shift_sources(repo, machine_config, day_windows, known_views):
    """{(day, shift_id, shift_start): (source_rows, history_exists)} for every shift.

    Uses the repository's batched reads when available (one production statement and one
    existence statement per BATCH_DAYS days); otherwise the per-shift reads. The first
    shift of each day carries FactoryDB's 5-day counter look-back in both paths.
    """
    # The main query reads only the shift window (FactoryDB PartCountController); the first shift's look-back is a
    # separate step afterwards that may REPLACE its first row (_apply_counter_lookback), exactly as FactoryDB does.
    specs_with_lookback = shift_specs(day_windows)
    specs = [(key, dict(spec, counter_lookback_start=None)) for key, spec in specs_with_lookback]
    out = _fetch_main_rows(repo, machine_config, specs, known_views)
    return _apply_counter_lookback(repo, machine_config, specs_with_lookback, out)


def _apply_counter_lookback(repo, machine_config, specs, out):
    if not hasattr(repo, "production_screen_lookback_row"):
        return out
    # Which of the look-back days have a daily view is read ONCE for every first shift of the request (it was one
    # catalog query per production day: 5,075 queries, 35-50 s for a complete-dataset production question).
    known = None
    try:
        import inspect
        if "known_views" in inspect.signature(repo.production_screen_lookback_row).parameters:
            lookback_days = sorted({spec["window"].start.date() - timedelta(days=i)
                                    for key, spec in specs if spec.get("counter_lookback_start") is not None
                                    for i in range(1, int(getattr(repo, "PART_COUNT_LOOKBACK_DAYS", COUNTER_LOOKBACK.days)) + 1)})
            known = set(repo.existing_views(machine_config.machine_id, lookback_days)) if lookback_days else set()
    except Exception:
        known = None                                   # each look-back then checks its own days, as before
    for key, spec in specs:
        rows, exists = out.get(key, ([], False))
        if spec.get("counter_lookback_start") is None or not rows:
            continue
        if known is not None:
            replacement = repo.production_screen_lookback_row(machine_config, spec["window"].start, rows[0],
                                                              known_views=known)
        else:
            replacement = repo.production_screen_lookback_row(machine_config, spec["window"].start, rows[0])
        if replacement is not None:
            out[key] = ([replacement] + list(rows[1:]), exists)
    return out


def _fetch_main_rows(repo, machine_config, specs, known_views):
    out = {}
    if hasattr(repo, "production_screen_rows_batch") and hasattr(repo, "history_rows_exist_many"):
        request_days = len({key[0] for key, _ in specs})
        per_day = max(1, len(specs) // max(1, request_days))
        size = BATCH_DAYS * per_day
        # the cache layer re-checks stored shifts by the length of the whole question, not of each batch
        extra = {}
        try:
            import inspect
            if "request_days" in inspect.signature(repo.production_screen_rows_batch).parameters:
                extra = {"request_days": request_days}
        except (TypeError, ValueError):
            extra = {}
        for i in range(0, len(specs), size):
            chunk = specs[i:i + size]
            rows = repo.production_screen_rows_batch(machine_config, [s for _, s in chunk], known_views=known_views,
                                                     **extra)
            exists = repo.history_rows_exist_many(machine_config.machine_id, [s["window"] for _, s in chunk])
            for (key, _), r, e in zip(chunk, rows, exists):
                out[key] = (r, e)
        return out
    for key, s in specs:
        rows = repo.production_screen_shift_rows(machine_config, s["window"], s["shift_end"],
                                                 known_views=known_views,
                                                 counter_lookback_start=s["counter_lookback_start"])
        out[key] = (rows, repo.history_rows_exist(machine_config.machine_id, s["window"]))
    return out


def _parallel_workers() -> int:
    raw = os.environ.get("MFGAI_PARALLEL_QUERIES", "").strip()
    return int(raw) if raw.isdigit() else 4


def _worker_repo_factory(repo):
    """A function building a short-lived copy of ``repo`` on its own read-only FactoryDB connection (same factory, DSN,
    session policy and settings; same mfgai_app store and memo contents), or None when ``repo`` cannot be copied.
    Mirrors AggregatedRepository.prefetch_checks."""
    from .aggregates import AggregatedRepository
    if type(repo) is not AggregatedRepository:
        return None
    inner = repo._inner
    connect = getattr(inner, "_connect", None)
    if connect is None:
        return None

    from .aggregates import PgAggregateStore

    def make():
        w_inner = type(inner)(connect(), inner.settings, connect=None,
                              plant_timezone=getattr(inner, "plant_timezone", None), settings_refresh_seconds=1e9)
        # its own mfgai_app connection too: stored shift rows are ~3 MB per machine-week, and the shared store
        # reads them one worker at a time behind its lock (measured 2026-11-12: ~20 s of a 23 s plant summary)
        store = repo._store
        if isinstance(store, PgAggregateStore):
            store = PgAggregateStore(store._connect)
        w = AggregatedRepository(w_inner, store, on_demand_days=repo._on_demand_days)
        for name in ("_memo_store", "_fp_cache", "_latest", "_first", "_view_days"):
            if name in repo.__dict__:
                setattr(w, name, dict(repo.__dict__[name]))
        return w
    return make


def _merge_memos(repo, worker) -> None:
    """Hand a worker's memo entries back to ``repo`` (newest wins), as prefetch_checks does, so later steps of the
    same request (e.g. the comparison's other metrics) reuse them."""
    for name, ts in (("_memo_store", 0), ("_fp_cache", 0), ("_latest", 1), ("_first", 1), ("_view_days", 0)):
        source = worker.__dict__.get(name)
        if not source:
            continue
        target = repo.__dict__.setdefault(name, {})
        for k, v in list(source.items()):
            cur = target.get(k)
            try:
                if cur is None or v[ts] > cur[ts]:
                    target[k] = v
            except Exception:
                _LOG.debug("Comparing cached entry timestamps failed; keeping the existing entry", exc_info=True)


def _machine_parts(repo, ids, machine_part):
    """Yield (machine_id, part) in ``ids`` order. Machines are calculated concurrently on short-lived worker
    connections (``MFGAI_PARALLEL_QUERIES``, default 4; <= 1 or a repository that cannot be copied runs them one
    after another). Each machine's calculation is independent, and the caller merges the parts in machine order,
    so the result is the same either way. An exception is raised for the first machine (in order) that raised, as
    the sequential loop would; a machine whose worker could not connect is calculated on ``repo`` itself.

    Measured 2026-11-12: a 37-machine week took 106 s one machine after another (prepare + shift reads)."""
    make = _worker_repo_factory(repo)
    workers = min(_parallel_workers(), len(ids))
    if make is None or workers <= 1:
        for mid in ids:
            yield mid, machine_part(mid, repo)
        return
    from concurrent.futures import ThreadPoolExecutor
    results = {}

    def run(batch):
        try:
            w = make()
        except Exception:
            return None
        try:
            for mid in batch:
                try:
                    results[mid] = ("ok", machine_part(mid, w))
                except Exception as exc:          # re-raised below in machine order
                    results[mid] = ("raise", exc)
        finally:
            try:
                w._inner._conn.close()
            except Exception:
                _LOG.debug("Closing a database connection failed", exc_info=True)
            w_store = getattr(w, "_store", None)
            if w_store is not None and w_store is not getattr(repo, "_store", None) \
                    and getattr(w_store, "_conn", None) is not None:
                try:
                    w_store._conn.close()
                except Exception:
                    _LOG.debug("Closing a database connection failed", exc_info=True)
        return w

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for w in pool.map(run, [ids[i::workers] for i in range(workers)]):
            if w is not None:
                _merge_memos(repo, w)
    for mid in ids:
        kind, value = results.get(mid, ("missing", None))
        if kind == "missing":                     # its worker could not connect: calculate it here
            yield mid, machine_part(mid, repo)
        elif kind == "raise":
            raise value
        else:
            yield mid, value


def calculate(user_id, machine_ids, start_date, end_date, *, service=None):
    """Run FactoryDB PartCountQuery against read-only PostgreSQL daily-view rows."""
    from backend.authorization import get_authorized_machine_ids
    from .common import prepare
    from .errors import describe_error, error_code
    from .results import Result, Status
    from .shifts import resolve_shift_windows, shifts_from_rows
    from .window import TimeWindow

    try:
        start = date.fromisoformat(str(start_date)[:10])
        end = date.fromisoformat(str(end_date)[:10])
    except (TypeError, ValueError):
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "INVALID_DATE",
                "message": "A valid start and end date are required.", "data": None, "warnings": []}
    if end < start:
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "INVALID_DATE_RANGE",
                "message": "The end date must be on or after the start date.", "data": None, "warnings": []}
    ids = sorted({str(mid).strip().upper() for mid in (machine_ids or []) if str(mid).strip()})
    if not ids:
        # Plant-scope callers normally supply the authenticated scope from the
        # assistant pipeline. If it is absent, preserve source-availability
        # diagnostics before reporting the missing scope; never expand to all
        # machines as a fallback.
        try:
            if service is None:
                from backend.manufacturing_source import get_service
                get_service()
        except Exception as exc:
            from .errors import describe_error, error_code
            return {"status": "error", "state": "UNAVAILABLE", "reason_code": error_code(exc),
                    "message": "FactoryDB Production-screen data could not be read: " + describe_error(exc),
                    "data": None, "warnings": []}
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "MISSING_MACHINE",
                "message": "Select at least one authorized machine.", "data": None, "warnings": []}
    # Read the authoritative permission set once per operation. Calling
    # is_machine_authorized for each requested machine re-opened the identity
    # database connection and repeated the same user-permission SELECT N times.
    # This remains uncached across operations, so permission changes apply on
    # the next request; failure still produces an empty set and denies access.
    authorized_ids = get_authorized_machine_ids(user_id)
    if any(mid not in authorized_ids for mid in ids):
        return {"status": "error", "state": "UNAUTHORIZED", "reason_code": "MACHINE_ACCESS_DENIED",
                "message": "You are not authorized to access one or more requested machines.",
                "data": None, "warnings": []}
    try:
        if service is None:
            from backend.manufacturing_source import get_service
            service = get_service()
        repo = service.repo
        definitions = shifts_from_rows(repo.shift_rows())
        if not definitions:
            return {"status": "error", "state": "UNAVAILABLE", "reason_code": "NO_SHIFT_CONFIGURATION",
                    "message": "No enabled FactoryDB shifts are configured.", "data": None, "warnings": []}
        machines_out, all_records, warnings = [], [], []
        excluded = {}          # machine_id -> {state, reason_code, message}: unavailable, NEVER treated as zero
        any_partial = False
        any_source_rows = False
        window_cache = {}

        def windows_for(day):
            if day not in window_cache:
                window_cache[day] = resolve_shift_windows(definitions, day)
            return window_cache[day]

        # A request spanning the whole recorded fleet envelope is a complete-history request: each machine
        # is then judged against ITS OWN recorded span, not against the fleet-wide min/max.
        envelope = repo.history_date_range() if hasattr(repo, "history_date_range") else None
        complete_request = bool(envelope and envelope.get("min") and envelope.get("max")
                                and start <= envelope["min"].date() and end >= envelope["max"].date())
        # "Now" on the database clock (the clock FactoryDB timestamps are written against): shifts that have not
        # started are not part of any coverage, and the shift containing now is reported as in progress.
        current = _reference_now(repo)
        def machine_part(mid, repo):
            """One machine's Production-screen calculation and its contributions to the request result (merged by
            the caller in machine order, so the result does not depend on whether machines run concurrently)."""
            part = {"excluded": None, "warnings": [], "any_partial": False, "any_source_rows": False,
                    "machine_out": None}
            machine_started = time.perf_counter()
            machine_config = repo.get_machine(mid)
            if machine_config is None:
                part['excluded'] = {"state": "INVALID_INPUT", "reason_code": "UNKNOWN_MACHINE",
                                 "message": f"Machine '{mid}' is not configured in FactoryDB."}
                return part
            if machine_config.history_type != 1:
                part['excluded'] = {"state": "UNAVAILABLE", "reason_code": "PRODUCTION_SCREEN_HISTORY_TYPE_UNSUPPORTED",
                                 "message": "FactoryDB Production-screen calculations require the daily-view history "
                                            "source; this machine is configured for a different history type."}
                return part
            # per-machine coverage: its own recorded span, discovered separately for every machine
            bounds = (repo.machine_history_bounds(mid) if hasattr(repo, "machine_history_bounds") else None)
            coverage = {"requested_start": start.isoformat(), "requested_end": end.isoformat()}
            m_start, m_end = start, end
            first_record = last_record = None
            if bounds is not None:
                if bounds["status"] != "OK":
                    part['excluded'] = {"state": "NO_DATA" if bounds["status"] == "NO_ROWS" else "UNAVAILABLE",
                                     "reason_code": bounds["status"], "message": bounds.get("message")}
                    return part
                first_record, last_record = bounds["min"], bounds["max"]
                first, last = first_record.date(), last_record.date()
                coverage.update(recorded_start=first.isoformat(), recorded_end=last.isoformat(),
                                recorded_first_timestamp=first_record.isoformat(),
                                recorded_last_timestamp=last_record.isoformat())
                m_start, m_end = max(start, first), min(end, last)
                if m_start > m_end:
                    part['excluded'] = {"state": "NO_DATA", "reason_code": "OUTSIDE_RECORDED_HISTORY",
                                     "message": f"The requested period is outside this machine's recorded history "
                                                f"({first.isoformat()} to {last.isoformat()}); not counted as zero."}
                    return part
                # Requested days that have not started yet (e.g. "this week" asked on a Wednesday) are not a gap:
                # nothing can be recorded for them. Only already-elapsed uncovered days make the result partial.
                future_tail = (m_end < end and current is not None
                               and windows_for(m_end + timedelta(days=1))[0].start > current)
                if future_tail:
                    coverage["future_days_excluded"] = (end - m_end).days
                if (m_start, m_end) != (start, end) and not complete_request and not (m_start == start and future_tail):
                    part['any_partial'] = True
                    part['warnings'].append(f"{machine_config.machine_name}: recorded history covers only "
                                    f"{m_start.isoformat()} to {m_end.isoformat()} of the requested period; "
                                    "the remainder is uncovered, not zero.")
            coverage.update(effective_start=m_start.isoformat(), effective_end=m_end.isoformat())
            m_days = [date.fromordinal(m_start.toordinal() + n) for n in range((m_end - m_start).days + 1)]
            day_windows = [(day, windows_for(day)) for day in m_days]
            m_shifts = [shift for _, windows in day_windows for shift in windows]
            total_window = TimeWindow(min(sh.start for sh in m_shifts), max(sh.end for sh in m_shifts))
            prepared = prepare(repo, mid, total_window)
            if prepared.failure:
                failure = prepared.failure
                part['excluded'] = {"state": failure.status.value, "reason_code": failure.reason_code,
                                 "message": failure.message}
                return part
            view_less = len(prepared.fallback_days or ())
            if view_less > max_fallback_days() and hasattr(repo, "uncached_shift_days"):
                # Shifts already in the MFGAI day cache need no raw-history recomputation.
                view_less = min(view_less, repo.uncached_shift_days(machine_config, day_windows))
            if view_less > max_fallback_days():
                part['excluded'] = {"state": "UNAVAILABLE", "reason_code": SourceRangeNeedsDailyViews.category,
                                 "message": SourceRangeNeedsDailyViews.public_message}
                return part
            machine_records, daily, machine_daily_data = [], [], []
            transform_started = time.perf_counter()
            shift_totals = {}
            if prepared.fallback_days:
                part['warnings'].append("FactoryDB daily views were absent for some dates; the supplied "
                                "CreateMachineView SELECT was executed read-only against history.")
            if prepared.no_history_days:
                part['any_partial'] = True
                part['warnings'].append("No historical source rows were present on " + ", ".join(
                    d.isoformat() for d in prepared.no_history_days) + "; those dates are uncovered, not zero.")
            try:
                fetched = _fetch_shift_sources(repo, machine_config, day_windows, prepared.existing_view_days)
                for day, shift_windows in day_windows:
                    shift_rows = []
                    for shift in shift_windows:
                        shift_window = shift.window()
                        source_rows, source_exists = fetched[(day, shift.shift_id, shift.start)]
                        payload = [{
                            "machineid": row["machine_id"], "machinename": machine_config.machine_name,
                            "mainprogramname": row["program"], "productid": row["product_id"],
                            "workorderid": row["work_order_id"], "stdcycletime": row["standard_cycle_time"],
                            "tpct": row["tpct"], "starttime": row["starttime"], "endtime": row["endtime"],
                            "duratin": row["duration"], "tpctcount": row["tpctcount"],
                            "runningtime": row["runningtime"], "othertime": row["othertime"],
                        } for row in source_rows]
                        transformed, _ = _rows_from_response([payload + [{"ShiftName": shift.name,
                                                                           "Date": day.isoformat()}]])
                        for row in transformed:
                            row["date"] = day.isoformat()
                            row["shift_id"] = shift.shift_id
                            machine_records.append(row)
                        part['any_source_rows'] = part['any_source_rows'] or source_exists
                        state = classify_shift(shift.start, shift.end, source_exists, current, first_record)
                        in_progress = state == "SUCCESS" and current is not None and shift.end > current
                        shift_rows.append({"shift_id": shift.shift_id, "shift": shift.name,
                                           "start": shift.start.isoformat(), "end": shift.end.isoformat(),
                                           "status": state, "production": len(transformed) if source_exists else None,
                                           "in_progress": in_progress, "records": transformed})
                        machine_daily_data.append({
                            "date": day.isoformat(), "shift_id": shift.shift_id, "shift": shift.name,
                            "start": shift.start.isoformat(), "end": shift.end.isoformat(),
                            "production": len(transformed) if source_exists else None, "state": state,
                            "in_progress": in_progress,
                        })
                        aggregate = shift_totals.setdefault(shift.shift_id, {
                            "shift_id": shift.shift_id, "shift": shift.name, "production": 0,
                            "covered_days": 0, "missing_days": 0, "not_started_days": 0,
                            "outside_history_days": 0, "in_progress": False,
                        })
                        if source_exists:
                            aggregate["production"] += len(transformed)
                            aggregate["covered_days"] += 1
                            aggregate["in_progress"] = aggregate["in_progress"] or in_progress
                        elif state == "NOT_STARTED":
                            aggregate["not_started_days"] += 1        # future: not part of any coverage
                        elif state == "OUTSIDE_RECORDED_HISTORY":
                            # Before the machine's first record: not a gap in its history, but still an uncovered
                            # part of an explicitly requested period (a complete-history request is judged
                            # against the machine's own span instead).
                            aggregate["outside_history_days"] += 1
                            part['any_partial'] = part['any_partial'] or not complete_request
                        else:
                            aggregate["missing_days"] += 1            # a genuine gap: no rows in a shift that ran
                            part['any_partial'] = True
                    daily.append({"date": day.isoformat(), "shifts": shift_rows})
            except Exception as exc:
                # One machine's read failure must not erase the other machines' results.
                part['excluded'] = {"state": "ERROR", "reason_code": error_code(exc),
                                 "message": "Production-screen data could not be read: " + describe_error(exc)}
                return part
            transform_seconds = time.perf_counter() - transform_started
            aggregation_started = time.perf_counter()
            machine_total = sum(len(sh["records"]) for d in daily for sh in d["shifts"])
            _LOG.debug(
                "Production-screen machine calculation timings machine=%s transform_ms=%.3f aggregation_ms=%.3f "
                "machine_total_ms=%.3f shifts=%d records=%d",
                mid, transform_seconds * 1000, (time.perf_counter() - aggregation_started) * 1000,
                (time.perf_counter() - machine_started) * 1000, len(machine_daily_data), len(machine_records),
            )
            counter_ok = True
            if (machine_total == 0 and any(t["covered_days"] for t in shift_totals.values())
                    and hasattr(repo, "counter_readings_exist")):
                try:
                    counter_ok = repo.counter_readings_exist(mid, total_window)
                except SourceTimeout:
                    counter_ok = None
            if counter_ok is not True:
                # History rows exist but the part counter never reported a number: production is unknown,
                # not zero (verified case: VC-9, status 'B' Offline with counter 'B' for whole periods).
                part['excluded'] = {"state": "NO_DATA", "reason_code": "NO_COUNTER_READINGS",
                                 "message": f"{machine_config.machine_name}: history rows exist, but none has a valid "
                                            "part-counter reading in this period (counter 'B'/'NA'), so production "
                                            "cannot be established. This is missing data, not zero production."
                                 if counter_ok is False else
                                 f"{machine_config.machine_name}: zero parts were calculated and no valid "
                                 "part-counter reading was found in the most recent part of this period that could "
                                 "be checked in time, so production cannot be established. This is not reported "
                                 "as zero production."}
                return part
            # The longest unbroken run of shift occurrences without records (in shift order), so a long outage is
            # reported as one period instead of only a count of uncovered shifts.
            run, best = [], []
            for row in machine_daily_data:
                if row["state"] == "NO_DATA":
                    run.append(row)
                    if len(run) > len(best):
                        best = list(run)
                elif row["state"] == "SUCCESS":
                    run = []
            if best:
                coverage["largest_gap"] = {"from": best[0]["start"], "to": best[-1]["end"], "shifts": len(best)}
            coverage.update(
                covered_shifts=sum(t["covered_days"] for t in shift_totals.values()),
                gap_shifts=sum(t["missing_days"] for t in shift_totals.values()),
                not_started_shifts=sum(t["not_started_days"] for t in shift_totals.values()),
                outside_history_shifts=sum(t["outside_history_days"] for t in shift_totals.values()),
                in_progress=any(t["in_progress"] for t in shift_totals.values()))
            spans_request = (m_start, m_end) == (start, end) or bool(
                m_start == start and coverage.get("future_days_excluded"))
            coverage["state"] = ("COMPLETE" if coverage["gap_shifts"] == 0 and (
                complete_request or (spans_request and coverage["outside_history_shifts"] == 0)) else "PARTIAL")
            part['machine_out'] = ({"machine_id": mid, "machine_name": machine_config.machine_name,
                                 "total_production": machine_total,
                                 "coverage": coverage,
                                 "daily": daily, "daily_data": machine_daily_data,
                                 "shift_totals": list(shift_totals.values()), "records": machine_records})
            return part

        for mid, part in _machine_parts(repo, ids, machine_part):
            warnings.extend(part["warnings"])
            any_partial = any_partial or part["any_partial"]
            any_source_rows = any_source_rows or part["any_source_rows"]
            if part["excluded"] is not None:
                excluded[mid] = part["excluded"]
            elif part["machine_out"] is not None:
                machines_out.append(part["machine_out"])
                all_records.extend(part["machine_out"]["records"])
        if excluded:
            any_partial = any_partial or bool(machines_out)
            for mid, info in excluded.items():
                warnings.append(f"{mid}: {info['message']}")
        if not machines_out:
            first_id, info = next(iter(excluded.items()))
            only_empty = all(i["state"] == "NO_DATA" for i in excluded.values())
            return {"status": "no_data" if only_empty else "error", "state": info["state"] if len(excluded) == 1
                    else ("NO_DATA" if only_empty else "UNAVAILABLE"),
                    "reason_code": info["reason_code"], "message": info["message"] if len(excluded) == 1 else
                    "No selected machine has Production-screen data for this request.",
                    "data": {"machine_ids": ids, "start_date": start.isoformat(), "end_date": end.isoformat(),
                             "machines": []},
                    "excluded_machines": {k: v["message"] for k, v in excluded.items()},
                    "warnings": list(dict.fromkeys(warnings))}
        daily_data = [dict(row, machine_id=machine["machine_id"], machine_name=machine["machine_name"])
                      for machine in machines_out for row in machine["daily_data"]]
        shift_summary = [dict(row, machine_id=machine["machine_id"], machine_name=machine["machine_name"])
                         for machine in machines_out for row in machine["shift_totals"]]
        data = {"calculation_method": "production_screen", "calculation_method_label": METHOD_LABEL,
                "machine_ids": ids, "start_date": start.isoformat(), "end_date": end.isoformat(),
                "total_production": len(all_records), "machines": machines_out,
                "daily_data": daily_data, "shift_totals": shift_summary, "records": all_records,
                "excluded_machines": {k: v["message"] for k, v in excluded.items()},
                "coverage_state": ("COMPLETE" if machines_out and not excluded and not any_partial else "PARTIAL")}
        if len(machines_out) == 1:
            data["machine_id"] = machines_out[0]["machine_id"]
            data["machine_name"] = machines_out[0]["machine_name"]
        if not any_source_rows and not all_records and not excluded:
            return {"status": "no_data", "state": "NO_DATA", "reason_code": "NO_MATCHING_RECORDS",
                    "message": "No Production-screen history was recorded for the selected machines and period.",
                    "data": data, "warnings": list(dict.fromkeys(warnings))}
        return {"status": "partial" if any_partial else "success",
                "state": "PARTIAL" if any_partial else "SUCCESS",
                "reason_code": "PRODUCTION_SCREEN_COVERAGE_INCOMPLETE" if any_partial else None,
                "excluded_machines": {k: v["message"] for k, v in excluded.items()},
                "message": "FactoryDB Production-screen calculation completed." if not any_partial else
                           "Production-screen results contain uncovered dates or shifts.",
                "data": data, "warnings": list(dict.fromkeys(warnings))}
    except Exception as exc:
        return {"status": "error", "state": "ERROR", "reason_code": error_code(exc),
                "message": "FactoryDB Production-screen data could not be read: " + describe_error(exc),
                "data": None, "warnings": []}
