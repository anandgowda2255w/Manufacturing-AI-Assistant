"""Period trends of one metric (day / week / month / quarter / year) for one or several machines.

Every period value comes from the same verified calculation MFGAI uses for a single period:
* production  - FactoryDB Production-screen shift rows (factory_data/production_screen.py), summed per period
* oee, availability, performance, quality - FactoryDB OEE for the period window (factory_data/oee.py)
* downtime, rejection, setup - FactoryDB downtime / rejection / setup-time calculations for the period window
A period without recorded history is reported as missing (value None), never as zero. MFGAI also computes the
derived figures questions ask for: best/worst period, mean, median, largest rise/fall between consecutive recorded
periods, periods above/below a threshold, and the missing periods.
"""
from __future__ import annotations

import statistics
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

from backend.manufacturing_source import get_service
from factory_data.results import Status
from factory_data.window import TimeWindow
import logging

_log = logging.getLogger(__name__)

METRICS = {"production": "parts", "oee": "%", "availability": "%", "performance": "%", "quality": "%",
           "downtime": "minutes", "rejection": "parts", "setup": "minutes"}
GRANULARITIES = ("day", "week", "month", "quarter", "year")
MAX_PERIODS = 400


def _err(message, reason="INVALID_INPUT", state="INVALID_INPUT"):
    return {"status": "error", "state": state, "reason_code": reason, "message": message}


def period_bounds(start: date, end: date, granularity: str) -> List[tuple]:
    """[(label, first_day, last_day)] covering start..end, clipped to the request."""
    out, d = [], start
    while d <= end:
        if granularity == "day":
            a, b, label = d, d, d.isoformat()
        elif granularity == "week":
            a = d - timedelta(days=d.weekday())
            b, label = a + timedelta(days=6), f"week of {a.isoformat()}"
        elif granularity == "month":
            a = d.replace(day=1)
            b = (a.replace(year=a.year + 1, month=1) if a.month == 12 else a.replace(month=a.month + 1)) - timedelta(1)
            label = a.strftime("%Y-%m")
        elif granularity == "quarter":
            q = (d.month - 1) // 3
            a = date(d.year, q * 3 + 1, 1)
            b = (date(d.year + 1, 1, 1) if q == 3 else date(d.year, q * 3 + 4, 1)) - timedelta(1)
            label = f"{d.year} Q{q + 1}"
        else:
            a, b, label = date(d.year, 1, 1), date(d.year, 12, 31), str(d.year)
        out.append((label, max(a, start), min(b, end)))
        d = min(b, end) + timedelta(days=1)
    return out


def _value(svc, metric, mid, w: TimeWindow, dates=None) -> tuple:
    """(value, state) for one machine and window via the existing FactoryDB calculations.

    ``dates`` (first, last day of the trend period): an OEE value over several production days is FactoryDB's
    'Average OEE' (plain mean of the daily values, analytics/engine/daily_oee.py), as in a single-period question."""
    if metric in ("oee", "availability", "performance", "quality"):
        r = svc.oee([mid], w)
        key = {"oee": "oee_pct"}.get(metric, f"{metric}_pct")
        v = (r.data or {}).get(key) if isinstance(r.data, dict) else None
    elif metric == "downtime":
        r = svc.downtime([mid], w)
        s = (r.data or {}).get("total_downtime_seconds") if isinstance(r.data, dict) else None
        v = None if s is None else round(s / 60.0, 1)
    elif metric == "rejection":
        r = svc.rejections([mid], w)
        v = (r.data or {}).get("total_rejected") if isinstance(r.data, dict) else None
    else:
        r = svc.setup_time([mid], w)
        s = (r.data or {}).get("actual_setup_seconds") if isinstance(r.data, dict) else None
        v = None if s is None else round(s / 60.0, 1)
    ok = r.status in (Status.SUCCESS, Status.PARTIAL) and v is not None
    if ok and dates and metric in ("oee", "availability", "performance", "quality") and dates[0] != dates[1]:
        from analytics.engine import daily_oee
        days = daily_oee.days_between(svc, dates[0], dates[1])
        if isinstance(days, list) and 2 <= len(days) <= daily_oee.max_days():
            avg = daily_oee.average(svc, mid, days)
            if avg and avg["values"].get(metric) is not None:
                v = avg["values"][metric]
    return (v if ok else None), r.status.value


def _prefetch(svc, metric, ids, windows):
    """Evaluate, concurrently and up front, everything the per-period calculations below will read - the live view
    days of every (machine, period window) pair (each view day once per machine: prefetch_windows segments) and
    the per-window coverage / late-data / stored-bundle checks (prefetch_checks) - then return a service frozen at
    that same instant, so the unchanged sequential loop reads them from the repository memo instead of querying
    FactoryDB period after period. OEE reads a period only up to now (oee.get_oee), so those windows are clipped the
    same way. Any failure only skips the prefetch; results are the same calculations as before.

    Measured 2026-11-12: a 31-day daily OEE trend of 37 machines ran 1,147 view evaluations, 2,294 existence
    checks and 1,147 fingerprint counts one after another (366 s)."""
    repo = getattr(svc, "repo", None)
    if not hasattr(repo, "prefetch_windows"):
        return svc
    try:
        from factory_data.service import ManufacturingService
        frozen = svc._now()
        svc = ManufacturingService(svc.repo, svc.live, now=lambda: frozen)
        pairs = []
        for mid in ids:
            for w in windows:
                if w.start >= frozen:
                    continue
                if metric in ("oee", "availability", "performance", "quality") and w.end > frozen:
                    w = TimeWindow(w.start, frozen)
                pairs.append((mid, w))
        if len(pairs) < 2:
            return svc
        repo.prefetch_windows(pairs)
        if hasattr(repo, "prefetch_checks"):
            repo.prefetch_checks(pairs)
    except Exception:
        _log.warning("Prefetch failed; falling back to reading each window separately", exc_info=True)
    return svc


def _production(user_id, mid, start: date, end: date, periods) -> List[tuple]:
    from factory_data.production_screen import calculate
    res = calculate(user_id, [mid], start.isoformat(), end.isoformat())
    rows = []
    for m in ((res.get("data") or {}).get("machines") or []):
        rows.extend(m.get("daily_data") or [])
    out = []
    for label, a, b in periods:
        vals = [r["production"] for r in rows if a.isoformat() <= str(r.get("date"))[:10] <= b.isoformat()
                and r.get("production") is not None]
        out.append((sum(vals) if vals else None, "SUCCESS" if vals else (res.get("state") or "NO_DATA")))
    return out


def _max_avg_days():
    from analytics.engine import daily_oee
    return daily_oee.max_days()


def summarize(values: List[Dict[str, Any]], threshold: Optional[float] = None) -> Dict[str, Any]:
    rec = [v for v in values if v["value"] is not None]
    s: Dict[str, Any] = {"recorded_periods": len(rec), "missing_periods": [v["period"] for v in values
                                                                            if v["value"] is None]}
    if not rec:
        return s
    nums = [v["value"] for v in rec]
    best, worst = max(rec, key=lambda v: v["value"]), min(rec, key=lambda v: v["value"])
    s.update(highest={"period": best["period"], "value": best["value"]},
             lowest={"period": worst["period"], "value": worst["value"]},
             mean=round(statistics.fmean(nums), 2), median=round(statistics.median(nums), 2),
             total=round(sum(nums), 2), first={"period": rec[0]["period"], "value": rec[0]["value"]},
             last={"period": rec[-1]["period"], "value": rec[-1]["value"]})
    if len(rec) > 1:
        steps = [{"from": a["period"], "to": b["period"], "change": round(b["value"] - a["value"], 2)}
                 for a, b in zip(rec, rec[1:])]
        s["largest_rise"] = max(steps, key=lambda x: x["change"])
        s["largest_fall"] = min(steps, key=lambda x: x["change"])
        s["spread"] = round(max(nums) - min(nums), 2)
        s["stdev"] = round(statistics.pstdev(nums), 2)
        s["direction"] = ("rising" if rec[-1]["value"] > rec[0]["value"] else
                          "falling" if rec[-1]["value"] < rec[0]["value"] else "flat")
    if threshold is not None:
        s["threshold"] = threshold
        s["periods_above_threshold"] = [v["period"] for v in rec if v["value"] > threshold]
        s["periods_below_threshold"] = [v["period"] for v in rec if v["value"] < threshold]
    return s


def get_metric_trend(metric, start_date, end_date, granularity="day", machine_id=None, machine_ids=None,
                     threshold=None, user_id=None):
    metric = str(metric or "").strip().lower()
    metric = {"output": "production", "parts": "production", "rejections": "rejection", "rejected": "rejection",
              "setup time": "setup", "utilisation": "availability"}.get(metric, metric)
    granularity = str(granularity or "day").strip().lower()
    granularity = {"daily": "day", "days": "day", "weekly": "week", "weeks": "week", "monthly": "month",
                   "months": "month", "quarterly": "quarter", "quarters": "quarter", "yearly": "year",
                   "annual": "year", "annually": "year", "years": "year"}.get(granularity, granularity)
    if metric not in METRICS:
        return _err(f"Trends are available for {', '.join(METRICS)}; '{metric}' is not one of them.",
                    "UNSUPPORTED_TREND_METRIC")
    if granularity not in GRANULARITIES:
        return _err("Choose a trend period of day, week, month, quarter or year.", "INVALID_GRANULARITY")
    try:
        start, end = date.fromisoformat(str(start_date)[:10]), date.fromisoformat(str(end_date)[:10])
    except (TypeError, ValueError):
        return _err("A valid start and end date are required.", "INVALID_PERIOD")
    if end < start:
        return _err("The end date is before the start date.", "INVALID_PERIOD")
    periods = period_bounds(start, end, granularity)
    coarsened_from = None
    while len(periods) > MAX_PERIODS and granularity != "year":
        # too many points for one answer or chart: step up to the next calendar unit and say so
        coarsened_from = coarsened_from or granularity
        granularity = GRANULARITIES[GRANULARITIES.index(granularity) + 1]
        periods = period_bounds(start, end, granularity)
    ids = [machine_id] if machine_id else list(machine_ids or [])
    if not ids:
        return _err("Name a machine (or machines) for the trend.", "MACHINE_REQUIRED")
    svc = get_service()
    names = {m.machine_id: m.machine_name for m in svc.repo.list_machines()}
    windows = [TimeWindow(datetime.combine(a, time.min), datetime.combine(b + timedelta(days=1), time.min))
               for _, a, b in periods]
    if metric != "production":
        svc = _prefetch(svc, metric, ids, windows)
    out_machines = []
    for mid in ids:
        if metric == "production":
            vals = _production(user_id, mid, start, end, periods)
        else:
            vals = [_value(svc, metric, mid, w, (a, b)) for w, (_, a, b) in zip(windows, periods)]
        series = [{"period": label, "start": a.isoformat(), "end": b.isoformat(), "value": v, "state": st}
                  for (label, a, b), (v, st) in zip(periods, vals)]
        out_machines.append({"machine_id": mid, "machine_name": names.get(mid, mid), "series": series,
                             "summary": summarize(series, threshold)})
    if not any(m["summary"]["recorded_periods"] for m in out_machines):
        return {"status": "error", "state": "NO_DATA", "reason_code": "NO_MATCHING_RECORDS",
                "message": "No records exist for that machine and period, so there is no trend to show.",
                "data": {"metric": metric, "granularity": granularity, "machines": out_machines}}
    return {"status": "success", "state": "SUCCESS", "message": "", "warnings": [],
            "data": {"metric": metric, "unit": METRICS[metric], "granularity": granularity,
                     "start_date": start.isoformat(), "end_date": end.isoformat(), "machines": out_machines,
                     "basis": "Each period uses the same FactoryDB calculation as a single-period question; periods "
                              "without records are missing, not zero."
                              + (" An OEE value for a period of several days is the plain average of its daily "
                                 "values (FactoryDB's 'Average OEE'), up to "
                                 f"{_max_avg_days()} days per period; longer periods are pooled."
                                 if metric in ("oee", "availability", "performance", "quality")
                                 and granularity != "day" else "")
                              + (f" The range has too many {coarsened_from}s to show one by one, so values are "
                                 f"per {granularity}." if coarsened_from else "")}}
