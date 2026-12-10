"""Shared helpers: result envelopes, the source-unavailable guard, production-day periods, machine and scope resolution.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Optional

from backend import manufacturing_source as _source
from backend.manufacturing_source import ManufacturingSourceUnavailable
from factory_data import shifts as factory_data_shifts
from factory_data.results import Result, Status
from factory_data.window import TimeWindow
import logging

_log = logging.getLogger(__name__)


def get_service():
    """The process-wide FactoryDB service, looked up on every call (the one place tests patch)."""
    return _source.get_service()


def _err(message: str, *, state: str = "ERROR", reason_code: str = "ERROR", data=None, warnings=None):
    out = {"status": "error", "state": state, "reason_code": reason_code, "message": message}
    if data is not None:
        out["data"] = data
    if warnings:
        out["warnings"] = list(warnings)
    return out


def _from_result(res: Result, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Legacy envelope: only a complete SUCCESS is "success"; everything else is an error that still
    carries the precise state, reason and any partial data."""
    if res.status == Status.SUCCESS:
        return {"status": "success", "state": "SUCCESS", "data": data if data is not None else res.data,
                "message": "", "warnings": list(res.warnings)}
    # A PARTIAL result keeps the function's own payload shape (e.g. OEE percentages), not the raw service dict.
    payload = data if (data is not None and res.status == Status.PARTIAL) else res.data
    return _err(res.message or res.status.value, state=res.status.value,
                reason_code=res.reason_code or res.status.value, data=payload, warnings=res.warnings)


def _guard(fn):
    """Controlled errors instead of exceptions when the source is unavailable."""
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except ManufacturingSourceUnavailable as exc:
            return _err(exc.message, state="UNAVAILABLE", reason_code=exc.category)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    wrapper.__wrapped__ = fn          # inspect.signature() sees the real parameters
    return wrapper


def _to_date(v) -> Optional[_dt.date]:
    if v is None:
        return None
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    return _dt.date.fromisoformat(str(v)[:10])


def _day_windows(svc, start, end):
    """Resolve production days from one shift-configuration read per request.

    FactoryDB's shift schedule is configuration, not daily history. Re-reading
    it for every calendar day multiplied round trips for long comparisons and
    rankings without changing the production-day boundaries.
    """
    s, e = _to_date(start), _to_date(end)
    if s is None or e is None or e < s:
        return Result.invalid("A valid start and end date are required.", reason_code="INVALID_PERIOD")
    try:
        rows = svc.repo.shift_rows()
    except Exception as exc:
        from factory_data.errors import describe_error, error_code
        return Result.error(f"Shift configuration could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=factory_data_shifts.SOURCE)
    if not rows:
        return Result.unavailable(
            "No enabled shifts are configured in FactoryDB, so production days cannot be resolved.",
            reason_code="NO_SHIFT_CONFIGURATION", source=factory_data_shifts.SOURCE)
    try:
        definitions = factory_data_shifts.shifts_from_rows(rows)
    except Exception as exc:
        from factory_data.errors import describe_error, error_code
        return Result.error(f"FactoryDB shift configuration is invalid: {describe_error(exc)}",
                            reason_code=error_code(exc), source=factory_data_shifts.SOURCE)
    out, d = [], s
    while d <= e:
        windows = factory_data_shifts.resolve_shift_windows(definitions, d)
        if not windows:
            return Result.unavailable("FactoryDB has no usable shift windows for the requested period.",
                                      reason_code="NO_SHIFT_CONFIGURATION", source=factory_data_shifts.SOURCE)
        out.append((d, TimeWindow(windows[0].start, windows[0].start + _dt.timedelta(days=1))))
        d += _dt.timedelta(days=1)
    return out


def _period(svc, start, end):
    days = _day_windows(svc, start, end)
    if isinstance(days, Result):
        return days
    return TimeWindow(days[0][1].start, days[-1][1].end)


def _resolve_machine(svc, machine_id) -> Optional[str]:
    if machine_id is None:
        return None
    wanted = str(machine_id).strip().lower()
    for m in svc.repo.list_machines():
        if m.machine_id.lower() == wanted:
            return m.machine_id
    return None


def _scope(svc, machine_ids):
    """(ids, all_flag) for a plant-level call. ``machine_ids`` None = every enabled FactoryDB machine; a list limits the
    calculation to those machines (authorization scope). Returns (None, error envelope) when the scope is empty."""
    if machine_ids is None:
        return (None, True), None
    ids = _canonical_ids(svc, machine_ids)[0]
    if not ids:
        return None, _err("No machines are available in the requested scope.", state="NO_DATA",
                          reason_code="NO_MACHINES_IN_SCOPE")
    return (ids, False), None


def _prefetch_fleet(svc, ids, w, oee=False):
    """Evaluate the live (open) view days and the per-machine checks of every machine of a plant-level call
    concurrently, then return a service frozen at that same instant so the unchanged per-machine calculations read
    them from the memo (same statements, same windows - see _metric_table). Any failure only skips the prefetch."""
    if not hasattr(getattr(svc, "repo", None), "prefetch_windows"):
        return svc
    try:
        from factory_data.service import ManufacturingService
        ids = list(ids) if ids else [m.machine_id for m in svc.repo.list_machines()]
        if len(ids) < 2:
            return svc
        frozen = svc._now()
        svc = ManufacturingService(svc.repo, svc.live, now=lambda: frozen)
        if w.start >= frozen:
            return svc
        # oee.get_oee reads only the period up to now (its eff_window), so that is the one window to prefetch; also
        # prefetching the full open period evaluated every machine's open day a second time for nothing
        # (measured 2026-11-12, 'today' for 37 machines: 15.9 s -> 11.7 s, identical results)
        ow = TimeWindow(w.start, frozen) if (oee and w.end > frozen) else w
        pairs = [(mid, ow) for mid in ids]
        svc.repo.prefetch_windows(pairs)
        if hasattr(svc.repo, "prefetch_checks"):
            # coverage, late-data and stored-bundle checks of every machine, concurrently (long periods)
            svc.repo.prefetch_checks(pairs)
    except Exception:
        _log.warning("Prefetch failed; falling back to reading each window separately", exc_info=True)
    return svc


def _minutes(seconds) -> Optional[float]:
    return None if seconds is None else round(seconds / 60.0, 2)


def _canonical_ids(svc, machine_ids):
    """(canonical ids in the caller's order, unknown inputs). None -> every enabled FactoryDB machine."""
    catalogue = svc.repo.list_machines()
    if machine_ids is None:
        return [m.machine_id for m in catalogue], []
    by_lower = {m.machine_id.lower(): m.machine_id for m in catalogue}
    out, unknown, seen = [], [], set()
    for m in machine_ids:
        key = str(m).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        (out if key in by_lower else unknown).append(by_lower.get(key, str(m)))
    return out, unknown
