"""Shift resolution and shift-wise KPIs (P2 Day 4).

Verified FactoryDB rules
----------------------
* Shifts = ``shiftsettings`` rows with ``enable1 = true`` ordered by ``slno``
  (DBConnection.GetShiftDetails). Reporting does NOT consult ``shiftmanager``.
* Only the time-of-day of ``starttime``/``endtime`` is used; the date comes
  from the requested date (Utility.GetShiftTimingsWithDate).
* Shift ids used by reports are positional: first enabled shift = 1, etc.
* Cross-midnight: if a shift's end time-of-day <= its start time-of-day, then for
  every shift j >= i the END gains one day, and every shift after i gains one
  day on its START (exact port of the loop in GetShiftTimingsWithDate).
* The production day starts at the first enabled shift's start time
  (DBConnection.GetFirstShiftStartTime).
* All times are naive server-local time.

MFGAI never substitutes default shifts: no enabled shifts -> UNAVAILABLE.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Dict, List, Optional, Sequence

from .results import DataClass, Result, Status
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:shiftsettings"


@dataclass(frozen=True)
class ShiftDef:
    slno: int
    name: str
    start_tod: time
    end_tod: time


@dataclass(frozen=True)
class ShiftWindow:
    shift_id: int            # positional id (1-based) as FactoryDB reports use
    slno: int
    name: str
    start: datetime
    end: datetime

    def window(self) -> TimeWindow:
        return TimeWindow(self.start, self.end)


def shifts_from_rows(rows: Sequence[dict]) -> List[ShiftDef]:
    return [ShiftDef(int(r["slno"]), str(r["name"]),
                     r["start"].time().replace(microsecond=0),
                     r["end"].time().replace(microsecond=0)) for r in rows]


def resolve_shift_windows(defs: Sequence[ShiftDef], day: date) -> List[ShiftWindow]:
    """Exact port of Utility.GetShiftTimingsWithDate."""
    starts = [datetime.combine(day, d.start_tod) for d in defs]
    ends = [datetime.combine(day, d.end_tod) for d in defs]
    n = len(defs)
    for i in range(n):
        if ends[i].time() <= starts[i].time():
            for j in range(i, n):
                if j < n - 1:
                    starts[j + 1] += timedelta(days=1)
                ends[j] += timedelta(days=1)
    return [ShiftWindow(k + 1, d.slno, d.name, starts[k], ends[k]) for k, d in enumerate(defs)]


def validate_windows(windows: Sequence[ShiftWindow]) -> List[str]:
    """Report configuration problems; never repairs them."""
    problems: List[str] = []
    names = [w.name for w in windows]
    for dup in {n for n in names if names.count(n) > 1}:
        problems.append(f"Shift name '{dup}' is used more than once.")
    for w in windows:
        if not w.end > w.start:
            problems.append(f"Shift '{w.name}' has a non-positive length.")
    for a, b in zip(windows, windows[1:]):
        if b.start < a.end:
            problems.append(f"Shift '{b.name}' starts before shift '{a.name}' ends (overlap).")
        elif b.start > a.end:
            problems.append(f"There is a gap between shift '{a.name}' and shift '{b.name}'.")
    return problems


def get_shift_windows(repo, day: date) -> Result:
    try:
        rows = repo.shift_rows()
    except Exception as exc:
        return Result.error(f"Shift configuration could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)
    if not rows:
        return Result.unavailable(
            "No enabled shifts are configured in FactoryDB, so shifts cannot be resolved. No "
            "default schedule is assumed.", reason_code="NO_SHIFT_CONFIGURATION", source=SOURCE)
    wins = resolve_shift_windows(shifts_from_rows(rows), day)
    problems = validate_windows(wins)
    data = {"date": day.isoformat(), "production_day_start": wins[0].start.isoformat(),
            "shifts": [{"shift_id": w.shift_id, "slno": w.slno, "name": w.name,
                        "start": w.start.isoformat(), "end": w.end.isoformat()} for w in wins]}
    res = Result.success(data, source=SOURCE, warnings=problems)
    res.windows = wins          # convenience for callers in-process
    return res


def select_shift(wins: Sequence[ShiftWindow], ref) -> Result:
    """Pick a shift by positional id, slno, or (case-insensitive) name."""
    text = str(ref).strip()
    by_name = [w for w in wins if w.name.lower() == text.lower()]
    if len(by_name) == 1:
        return Result.success({"shift": by_name[0]})
    if len(by_name) > 1:
        return Result.invalid(f"Shift name '{text}' is ambiguous.", reason_code="AMBIGUOUS_SHIFT")
    if text.isdigit():
        hits = [w for w in wins if w.shift_id == int(text)]
        if len(hits) == 1:
            return Result.success({"shift": hits[0]})
    return Result.invalid(f"Shift '{text}' is not configured. Available: "
                          + ", ".join(w.name for w in wins), reason_code="UNKNOWN_SHIFT")


# Shift-wise KPIs
_KPI_KEYS = {
    "production": ("part_count",),
    "oee": ("oee_pct", "availability_pct", "performance_pct", "quality_pct"),
    "downtime": ("total_downtime_seconds", "idle_seconds", "alarm_seconds"),
    "rejections": ("total_rejected",),
}


def shift_kpis(repo, machine_id: str, win: ShiftWindow, metrics: Sequence[str],
               now: Callable[[], datetime] = datetime.now) -> Dict[str, dict]:
    from . import downtime, oee, production, rejections
    out: Dict[str, dict] = {}
    w = win.window()
    fns = {
        "production": lambda: production.get_production(repo, machine_id, w, by_program=False),
        "oee": lambda: oee.get_oee(repo, machine_id, w, now=now),
        "downtime": lambda: downtime.get_downtime(repo, machine_id, w),
        "rejections": lambda: rejections.get_rejections(repo, machine_id, w),
    }
    for metric in metrics:
        r = fns[metric]()
        vals = {k: (r.data or {}).get(k) for k in _KPI_KEYS[metric]} if r.data else {}
        out[metric] = {"status": r.status.value, "reason_code": r.reason_code,
                       "message": r.message, "is_final": r.is_final, "values": vals}
    return out


def compare_shifts(repo, machine_id: str, day: date, *, metrics: Sequence[str] = ("production",),
                   shifts: Optional[Sequence] = None,
                   now: Callable[[], datetime] = datetime.now) -> Result:
    """Compare shifts of one production day for one machine."""
    bad = [m for m in metrics if m not in _KPI_KEYS]
    if bad or not metrics:
        return Result.invalid("Choose at least one valid metric: "
                              + ", ".join(sorted(_KPI_KEYS)) + ".", reason_code="INVALID_METRIC")
    r = get_shift_windows(repo, day)
    if r.status != Status.SUCCESS:
        return r
    wins: List[ShiftWindow] = r.windows
    chosen = wins
    if shifts:
        chosen = []
        for ref in shifts:
            sel = select_shift(wins, ref)
            if sel.status != Status.SUCCESS:
                return sel
            chosen.append(sel.data["shift"])
    if len(chosen) < 2:
        return Result.invalid("A shift comparison needs at least two shifts.",
                              reason_code="TOO_FEW_SHIFTS")
    rows, warnings = [], list(r.warnings)
    current = now()
    for win in chosen:
        if win.start >= current:
            rows.append({"shift": win.name, "shift_id": win.shift_id, "start": win.start.isoformat(),
                         "end": win.end.isoformat(), "state": "NOT_STARTED", "kpis": {}})
            continue
        kp = shift_kpis(repo, machine_id, win, metrics, now)
        rows.append({"shift": win.name, "shift_id": win.shift_id, "start": win.start.isoformat(),
                     "end": win.end.isoformat(),
                     "state": "IN_PROGRESS" if win.end > current else "COMPLETE", "kpis": kp})
    warnings.append("FactoryDB report windows are inclusive at both ends: a 15-minute bucket that "
                    "starts exactly at a shift boundary is counted in both adjacent shifts.")
    statuses = {k["status"] for row in rows for k in row["kpis"].values()}
    ok = statuses == {"SUCCESS"} and all(row["state"] == "COMPLETE" for row in rows)
    data = {"machine_id": machine_id, "date": day.isoformat(), "metrics": list(metrics),
            "shifts": rows}
    if ok:
        return Result.success(data, source=SOURCE, warnings=warnings)
    if "SUCCESS" in statuses or "PARTIAL" in statuses:
        return Result.partial(data, "SHIFT_KPIS_INCOMPLETE",
                              "Some shifts or metrics are incomplete, not started or unavailable.",
                              source=SOURCE, warnings=warnings, data_class=DataClass.HISTORICAL)
    return Result.no_data("No shift in that day has data for the requested metrics.",
                          reason_code="NO_SHIFT_DATA", source=SOURCE)


def compare_shift_across_days(repo, machine_id: str, shift_ref, days: Sequence[date], *,
                              metrics: Sequence[str] = ("production",),
                              now: Callable[[], datetime] = datetime.now) -> Result:
    """Comparable-period selection: the SAME shift on different days."""
    if len(set(days)) < 2:
        return Result.invalid("Provide at least two different dates.", reason_code="TOO_FEW_DATES")
    rows, warnings = [], []
    for d in sorted(set(days)):
        r = get_shift_windows(repo, d)
        if r.status != Status.SUCCESS:
            return r
        sel = select_shift(r.windows, shift_ref)
        if sel.status != Status.SUCCESS:
            return sel
        win = sel.data["shift"]
        if win.start >= now():
            rows.append({"date": d.isoformat(), "state": "NOT_STARTED", "kpis": {}})
            continue
        rows.append({"date": d.isoformat(), "start": win.start.isoformat(), "end": win.end.isoformat(),
                     "state": "IN_PROGRESS" if win.end > now() else "COMPLETE",
                     "kpis": shift_kpis(repo, machine_id, win, metrics, now)})
        warnings += r.warnings
    statuses = {k["status"] for row in rows for k in row["kpis"].values()}
    data = {"machine_id": machine_id, "shift": str(shift_ref), "days": rows, "metrics": list(metrics)}
    if statuses == {"SUCCESS"} and all(r["state"] == "COMPLETE" for r in rows):
        return Result.success(data, source=SOURCE, warnings=sorted(set(warnings)))
    return Result.partial(data, "SHIFT_KPIS_INCOMPLETE",
                          "Some days are incomplete, not started or unavailable.", source=SOURCE,
                          warnings=sorted(set(warnings)))
