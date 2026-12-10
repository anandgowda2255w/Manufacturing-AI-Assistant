"""Coverage-aware comparison support: which machines can be compared fairly over which period.

Every machine's recorded span inside the requested period is read from FactoryDB (read-only, index-bounded
min/max on its configured history table) and its elapsed production days without any record are listed
(``history_days_with_rows``). Nothing here is machine-specific: spans, gaps and the common period are derived for
whatever machines are requested, from their own records.

Scenarios (one per comparison, plus the independent ``without_records`` list):

A  every machine with records covers the requested period, or all of them cover exactly the same part of it
   with the same gaps -> values are directly comparable; a highest/lowest machine can be named.
B  the machines cover the same span but with different gaps -> recorded values are shown, no definitive winner.
C  the machines cover different spans -> recorded values over the requested period are shown (not definitive), and
   a fair comparison is calculated over the common period every machine recorded (when one exists).
D  the recorded spans do not overlap -> no comparable ranking can be established; individual values are shown.
E  (flag) some machines have no record at all in the requested period -> unavailable, never zero.

Tolerance: two span boundaries closer than the FactoryDB freshness limit (``effective_stale_after_seconds``: a
multiple of FactoryDB's own default message interval) are treated as the same boundary, because a machine writes
samples at that cadence and adjacent samples cannot be told apart as a coverage difference.

Granularity: gaps are detected per production (calendar) day; a gap of a few hours inside a day that has records
is not detected here and is documented as such in the result note.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

from factory_data.window import TimeWindow

SCENARIO_TEXT = {
    "A": "All compared machines have comparable records for this period.",
    "B": "The machines cover the same span, but some have days without records.",
    "C": "The machines have records for different parts of the requested period.",
    "D": "The machines' recorded periods do not overlap, so no comparable ranking exists.",
    "NO_DATA": "None of the machines has records in this period.",
}


def _iso(v):
    return v.isoformat(sep=" ", timespec="seconds") if isinstance(v, datetime) else v


def tolerance_seconds(svc) -> int:
    try:
        tol = svc.repo.settings.effective_stale_after_seconds()
    except Exception:
        tol = None
    if tol is None:
        try:
            tol = int(svc.repo.settings.frequency_seconds)
        except Exception:
            tol = 0
    return int(tol)


def _now(svc) -> datetime:
    try:
        clock = getattr(svc, "_now", None) or getattr(svc.repo, "server_now", None)
        return clock() if clock else datetime.now()
    except Exception:
        return datetime.now()


def _in_window_bounds(repo, mid: str, w: TimeWindow):
    """(first, last) recorded inside w, or None. Falls back to whole-history bounds clipped to w."""
    if hasattr(repo, "history_bounds_in_window"):
        b = repo.history_bounds_in_window(mid, w)
        return (b["min"], b["max"]) if b else None
    if hasattr(repo, "machine_history_bounds"):
        b = repo.machine_history_bounds(mid)
        if b.get("status") != "OK":
            return None
    elif hasattr(repo, "machine_history_date_range"):
        b = repo.machine_history_date_range(mid)
        if not b:
            return None
    else:
        return None
    first, last = max(b["min"], w.start), min(b["max"], w.end)
    return (first, last) if first <= last else None


def can_assess(repo) -> bool:
    return any(hasattr(repo, a) for a in ("history_bounds_in_window", "machine_history_bounds",
                                          "machine_history_date_range"))


def _gap_days(repo, mid: str, first: datetime, last: datetime) -> Optional[List]:
    """Elapsed days between first and last record with no record at all (None = could not be checked)."""
    if not hasattr(repo, "history_days_with_rows") or last <= first:
        return []
    try:
        w = TimeWindow(first.replace(microsecond=0), last.replace(microsecond=0) + timedelta(seconds=1))
        observed = set(repo.history_days_with_rows(mid, w))
    except Exception:
        return None
    out, d = [], first.date()
    while d <= last.date():
        if d not in observed:
            out.append(d)
        d += timedelta(days=1)
    return out


def assess(svc, machine_ids: Sequence[str], window: TimeWindow, *, names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Coverage of each machine over ``window`` and the comparison scenario (see module docstring)."""
    repo = svc.repo
    tol = timedelta(seconds=tolerance_seconds(svc))
    now = _now(svc)
    effective_end = min(window.end, now) if now else window.end
    names = names or {}
    machines: Dict[str, Dict[str, Any]] = {}
    for mid in machine_ids:
        entry: Dict[str, Any] = {"machine_id": mid, "machine_name": names.get(mid, mid)}
        try:
            bounds = _in_window_bounds(repo, mid, window)
        except Exception as exc:                           # a failed read is not "no records"
            entry.update(state="ERROR", message=str(getattr(exc, "public_message", exc))[:200])
            machines[mid] = entry
            continue
        if not bounds:
            entry.update(state="NO_RECORDS")
            machines[mid] = entry
            continue
        first, last = bounds
        gaps = _gap_days(repo, mid, first, last)
        entry.update(state="COVERED", first=first, last=last, gap_days=gaps,
                     uncovered_start=(first - window.start) > tol,
                     uncovered_end=(effective_end - last) > tol)
        entry["complete"] = not entry["uncovered_start"] and not entry["uncovered_end"] and gaps == []
        machines[mid] = entry

    covered = [m for m in machines.values() if m["state"] == "COVERED"]
    without = [m["machine_id"] for m in machines.values() if m["state"] == "NO_RECORDS"]
    failed = [m["machine_id"] for m in machines.values() if m["state"] == "ERROR"]
    out: Dict[str, Any] = {"requested_start": _iso(window.start), "requested_end": _iso(window.end),
                           "effective_end": _iso(effective_end), "tolerance_seconds": int(tol.total_seconds()),
                           "without_records": without, "failed": failed, "common_window": None,
                           "common_comparable": False, "common_eligible": [], "comparable": False}
    if not covered:
        out["scenario"] = "NO_DATA"
    else:
        firsts = [m["first"] for m in covered]
        lasts = [m["last"] for m in covered]
        same_span = (max(firsts) - min(firsts) <= tol) and (max(lasts) - min(lasts) <= tol)
        gap_sets = {tuple(m["gap_days"] or ()) if m["gap_days"] is not None else None for m in covered}
        if all(m["complete"] for m in covered):
            out["scenario"], out["comparable"] = "A", True
        elif same_span and len(gap_sets) == 1 and None not in gap_sets:
            # identical recorded span and identical gaps: a like-for-like comparison of what was recorded
            out["scenario"], out["comparable"] = "A", True
            out["shared_limitation"] = True
        elif same_span:
            out["scenario"] = "B"
        else:
            start, end = max(firsts), min(lasts)
            if start >= end:
                out["scenario"] = "D"
            else:
                out["scenario"] = "C"
                out["common_window"] = {"start": _iso(start), "end": _iso(end)}
                common_days = {start.date() + timedelta(days=n) for n in range((end.date() - start.date()).days + 1)}
                eligible = []
                for m in covered:
                    inside = [d for d in (m["gap_days"] or []) if d in common_days]
                    m["common_gap_days"] = inside if m["gap_days"] is not None else None
                    if m["gap_days"] is not None and not inside:
                        eligible.append(m["machine_id"])
                out["common_eligible"] = eligible
                out["common_comparable"] = len(eligible) == len(covered) and len(eligible) >= 1
                out["_common_tw"] = TimeWindow(start.replace(microsecond=0), end.replace(microsecond=0)
                                               + timedelta(seconds=1))
    out["scenario_text"] = SCENARIO_TEXT[out["scenario"]]
    out["machines"] = {mid: _public(m) for mid, m in machines.items()}
    return out


def _public(m: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(m)
    for k in ("first", "last"):
        if k in out:
            out[k] = _iso(out[k])
    for k in ("gap_days", "common_gap_days"):
        if out.get(k) is not None:
            out[k + "_count"] = len(out[k])
            out[k] = [d.isoformat() for d in out[k][:31]]
    return out


def public(cov: Dict[str, Any]) -> Dict[str, Any]:
    """The assessment without in-process helpers (safe to serialise into results)."""
    return {k: v for k, v in cov.items() if not k.startswith("_")}


def common_window(cov: Dict[str, Any]) -> Optional[TimeWindow]:
    return cov.get("_common_tw")


def shared_shift_production(machines: Iterable[Dict[str, Any]], machine_ids: Sequence[str]) -> Dict[str, Any]:
    """Production over the shift occurrences in which EVERY listed machine has records (Production-screen data).

    Uses the per-shift results the Production-screen calculation already returned (no extra query). A shift
    occurrence where any machine has no rows, has not started, or lies before its history is left out for all.
    """
    by_machine = {m.get("machine_id"): m for m in machines if m.get("machine_id") in set(machine_ids)}
    if len(by_machine) < 2:
        return {"shift_count": 0, "values": {}}
    keyed = {}
    for mid, m in by_machine.items():
        keyed[mid] = {(r.get("date"), r.get("shift_id")): r for r in (m.get("daily_data") or [])}
    common = set.intersection(*[{k for k, r in rows.items() if r.get("state") == "SUCCESS"}
                                for rows in keyed.values()])
    values = {mid: sum(int(rows[k].get("production") or 0) for k in common) for mid, rows in keyed.items()}
    ordered = sorted(common, key=lambda k: (str(k[0]), int(k[1] or 0)))
    return {"shift_count": len(common), "values": values,
            "first": ordered[0] if ordered else None, "last": ordered[-1] if ordered else None}
