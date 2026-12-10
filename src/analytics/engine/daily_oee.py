"""FactoryDB's multi-day OEE: the plain mean of each production day's OEE ("Average OEE"), used by every OEE answer.

FactoryDB's OEE report (date-wise) lists one row per production day and shows an 'Average OEE' banner that is the PLAIN
mean of those daily OEE values, not one OEE over the pooled period. MFGAI follows it wherever a machine's OEE covers
several days: the single-machine answer, rankings, comparisons, trend periods longer than a day and the plant OEE. Before
1 Dec 2026 only the single-machine answer did, so "OEE of CY-52" (45.98%) and a ranking of the same machine and period
(42.09%, pooled) disagreed.

Rules (same as the single-machine answer had):
* OEE, availability, performance and quality are each the plain mean of the days that have a FactoryDB value; days
  without machine records are left out of the mean, never counted as 0. Rounded like FactoryDB's banner (toFixed(2)).
* A period of one production day is unchanged (its value is that day's value).
* Periods longer than ``max_days()`` (MFGAI_MAX_SHIFT_ANALYTICS_DAYS, default 31) keep the pooled value: one OEE
  evaluation per machine and day would be too slow there. The result says so (``POOLED_NOTE``).
* Utilisation and part counts are not averaged (the banner averages the OEE block only).
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional, Sequence, Tuple

from factory_data.results import Result, Status
from factory_data.window import TimeWindow
from analytics.engine._common import _day_windows

COMPONENTS = ("oee", "availability", "performance", "quality")
_SOURCE_KEYS = {"oee": "oee_pct", "availability": "availability_pct", "performance": "performance_pct",
                "quality": "quality_pct"}
BASIS_DAILY = "daily_average"
BASIS_POOLED_LONG = "pooled_long_period"


def max_days() -> int:
    from analytics.shift_analytics import max_days as shift_max_days
    return shift_max_days()


def pooled_note(day_count: int) -> str:
    return (f"The period has {day_count} days; daily OEE values (FactoryDB's 'Average OEE') are calculated for up to "
            f"{max_days()} days, so this is the pooled OEE of the whole period.")


def days_between(svc, start_date, end_date):
    """[(date, TimeWindow)] of the production days from ``start_date`` to ``end_date``, or a Result on failure."""
    return _day_windows(svc, start_date, end_date)


def days_in_window(svc, w: TimeWindow):
    """[(date, TimeWindow)] of the production days that start inside ``w``, each clipped to ``w`` (a period still
    running ends at its frozen 'now'). A Result on failure."""
    days = _day_windows(svc, (w.start - _dt.timedelta(days=1)).date(), w.end.date())
    if isinstance(days, Result):
        return days
    out = []
    for day, dw in days:
        if w.start <= dw.start < w.end:
            end = min(dw.end, w.end)
            out.append((day, dw if end == dw.end else TimeWindow(dw.start, end)))
    return out


def prefetch(svc, ids: Sequence[str], days: Sequence[Tuple[Any, TimeWindow]]) -> None:
    """Read every (machine, day) FactoryDB daily view once, concurrently, before the per-day evaluations."""
    repo = getattr(svc, "repo", None)
    if not hasattr(repo, "prefetch_windows") or not ids or len(days) < 2:
        return
    pairs = [(mid, dw) for mid in ids for _, dw in days]
    try:
        repo.prefetch_windows(pairs)
        if hasattr(repo, "prefetch_checks"):
            repo.prefetch_checks(pairs)
    except Exception:
        pass                                        # only a speed-up: the evaluations below read what they need


def average(svc, mid: str, days: Sequence[Tuple[Any, TimeWindow]]) -> Optional[Dict[str, Any]]:
    """{"values": {oee, availability, performance, quality}, "daily": [...]} for one machine, or None when the period
    has fewer than two production days or no day has a FactoryDB value."""
    from factory_data.dotnet_compat import js_to_fixed2
    if len(days) < 2:
        return None
    daily: List[Dict[str, Any]] = []
    for day, dw in days:
        r = svc.oee([mid], dw)
        d = r.data or {}
        if r.status not in (Status.SUCCESS, Status.PARTIAL) or d.get("oee_pct") is None:
            continue
        daily.append({"date": day.isoformat(), **{k: d.get(_SOURCE_KEYS[k]) for k in COMPONENTS},
                      "parts": d.get("part_count_total"),
                      "performance_basis_missing": bool(d.get("performance_basis_missing"))})
    if not daily:
        return None
    values = {}
    for k in COMPONENTS:
        vals = [x[k] for x in daily if x[k] is not None]
        values[k] = js_to_fixed2(sum(vals) / len(vals)) if vals else None
    return {"values": values, "daily": daily}


def apply_to_table(svc, values: Dict[str, Dict[str, Any]], w: TimeWindow) -> Optional[str]:
    """Replace the pooled OEE block in a {machine_id: {metric: value}} table with each machine's daily average.

    The pooled values stay under ``values[mid]["_pooled_oee"]``. Returns the basis used (BASIS_DAILY,
    BASIS_POOLED_LONG) or None when the window is a single day or the days could not be resolved."""
    ids = [mid for mid, v in values.items() if v.get("oee") is not None]
    if not ids:
        return None
    days = days_in_window(svc, w)
    if isinstance(days, Result) or len(days) < 2:
        return None
    if len(days) > max_days():
        return BASIS_POOLED_LONG
    prefetch(svc, ids, days)
    for mid in ids:
        avg = average(svc, mid, days)
        if avg is None:
            continue
        values[mid]["_pooled_oee"] = {k: values[mid].get(k) for k in COMPONENTS}
        values[mid].update({k: v for k, v in avg["values"].items() if v is not None})
    return BASIS_DAILY


def basis_of(values: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """The OEE basis a {machine_id: {...}} table was given by apply_to_table (None: single day / no OEE)."""
    return next((v["_oee_basis"] for v in values.values() if isinstance(v, dict) and v.get("_oee_basis")), None)


def basis_note(basis: Optional[str], w: Optional[TimeWindow] = None, svc=None) -> Optional[str]:
    """One sentence saying which multi-day OEE the answer shows."""
    if basis == BASIS_DAILY:
        return ("OEE, availability, performance and quality are each machine's plain average of its daily values over "
                "the period (FactoryDB's 'Average OEE'), the same figures as asking for one machine's OEE.")
    if basis == BASIS_POOLED_LONG:
        days = days_in_window(svc, w) if svc is not None and w is not None else None
        count = len(days) if isinstance(days, list) else None
        return (f"The period has {count or 'more than ' + str(max_days())} days; daily OEE values (FactoryDB's "
                f"'Average OEE') are calculated for up to {max_days()} days, so each machine's OEE here is pooled "
                "over the whole period.")
    return None
