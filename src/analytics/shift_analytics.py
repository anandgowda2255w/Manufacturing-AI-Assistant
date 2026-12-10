"""Shift-wise analytics over FactoryDB's configured shifts (OEE and its components, downtime, rejections, production).

Evidence and rules
------------------
* Shift windows are FactoryDB's own: ``shiftsettings`` (enabled, ordered by slno) resolved per production day with the
  exact port of ``Utility.GetShiftTimingsWithDate`` (factory_data/shifts.py), including shifts that cross midnight. The
  production day a shift belongs to is the day it is resolved for (FactoryDB's reporting-date assignment).
* OEE, availability, performance and quality of one shift occurrence are FactoryDB's OEE block evaluated over that
  shift's window (``factory_data.oee.get_oee``) - the same calculation FactoryDB's date-and-shift-wise OEE report uses
  (``Utility.GenerateDailyOeeUtilizationReportDateShiftWise``). Nothing is split or apportioned from daily values.
* Over several days, a shift's OEE pools that shift's OEE inputs (available, power, cutting and operation time,
  invalid times, SOP, parts, rejections) and applies the FactoryDB formulas once - the same way MFGAI evaluates any
  multi-day window. Percentages are never averaged.
* Downtime of a shift occurrence is FactoryDB's downtime calculation over the shift window (``get_downtime``); totals
  are sums of seconds.
* Rejections use FactoryDB's own shift attribution: the ``shiftid`` stored with each manual rejection entry
  (``GetRejectionList`` shift filter).
* Production is the existing Production-screen per-shift calculation (factory_data/production_screen.py).
* Missing data is never zero: occurrences without records are NO_DATA; shifts that have not started are
  NOT_STARTED; occurrences before the machine's first record are OUTSIDE_RECORDED_HISTORY; the current shift is
  IN_PROGRESS (values up to now).

Inclusive FactoryDB report bounds count a sample stamped exactly at a shift boundary in both adjacent shifts (U-03);
results say so.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from factory_data import shifts as factory_data_shifts
from factory_data.dotnet_compat import dotnet_round, js_to_fixed2
from factory_data.oee import OeeInputs, compute_oee
from factory_data.production_screen import classify_shift
from factory_data.results import Status
import logging

_log = logging.getLogger(__name__)

SUPPORTED_METRICS = ("oee", "availability", "performance", "quality", "utilization", "downtime", "rejection",
                     "production")
# utilization (FactoryDB: operation time / power time) comes from the same per-shift OEE evaluation
OEE_FAMILY = ("oee", "availability", "performance", "quality", "utilization")
# Each shift occurrence is one FactoryDB window evaluation (~0.6-1 s per machine-shift on this database, measured
# 2026-11-06). Longer ranges are refused with the reason instead of running for minutes.
DEFAULT_MAX_DAYS = 31
BOUNDARY_NOTE = ("FactoryDB report windows include both boundary timestamps, so a sample stamped exactly at a shift "
                 "change is counted in both adjacent shifts (FactoryDB behaviour).")


def max_days() -> int:
    raw = os.environ.get("MFGAI_MAX_SHIFT_ANALYTICS_DAYS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_MAX_DAYS


def _pct(x):
    return None if x is None else dotnet_round(x * 100.0, 2)


def _oee_from_pool(pool: Dict[str, float]) -> Dict[str, Optional[float]]:
    c = compute_oee(OeeInputs(pool["at"], pool["pt"], pool["ct"], pool["ot"], pool["tgit"], pool["tsit"],
                              pool["sop"], pool["parts"], pool["rejected"], int(pool["perf_calc"])))
    return {"oee": _pct(c.oee), "availability": _pct(c.availability), "performance": _pct(c.performance),
            "quality": _pct(c.quality), "utilization": dotnet_round(c.utilisation, 2)}


_OEE_KEYS = ("oee", "availability", "performance", "quality", "utilization")


def _plain_means(rows) -> Optional[Dict[str, Optional[float]]]:
    """FactoryDB's report rule: the plain mean of the shown rows' percentages (each row = one shift occurrence),
    rounded like the UI's ``toFixed(2)``. None when no row has an OEE."""
    rows = [r for r in rows if r.get("oee") is not None]
    if not rows:
        return None
    out = {}
    for k in _OEE_KEYS:
        vals = [r[k] for r in rows if r.get(k) is not None]
        out[k] = js_to_fixed2(sum(vals) / len(vals)) if vals else None
    return out


def _performance_basis_missing(pool: Dict[str, float]) -> bool:
    """True only when the POOLED inputs have no standard-cycle-time basis at all (SOP 0 with parts produced).

    Mirrors the single-window rule in factory_data.oee (SOP == 0, parts > 0, OeePerfCalc != 1). One occurrence without a
    cycle time (e.g. a day whose programs all record 'NA') must not mark a pooled shift whose other occurrences do
    have one: their SOP makes the pooled performance real."""
    return (pool.get("perf_calc") is not None and int(pool["perf_calc"]) != 1
            and float(pool.get("sop") or 0) == 0 and float(pool.get("parts") or 0) > 0)


def _empty_pool():
    return {"at": 0.0, "pt": 0.0, "ct": 0.0, "ot": 0.0, "tgit": 0.0, "tsit": 0.0, "sop": 0.0, "parts": 0.0,
            "rejected": 0.0, "perf_calc": None}


def calculate(svc, machine_id: str, start: date, end: date, metric: str) -> Dict[str, Any]:
    from factory_data import downtime as factory_data_downtime
    from factory_data import oee as factory_data_oee
    from factory_data import rejections as factory_data_rejections

    repo = svc.repo
    metric = metric if metric in SUPPORTED_METRICS else "oee"
    family = "oee" if metric in OEE_FAMILY else metric
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    m = repo.get_machine(machine_id)
    if m is None:
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "UNKNOWN_MACHINE",
                "message": f"Machine '{machine_id}' is not configured in FactoryDB."}
    if family != "production" and len(days) > max_days():
        return {"status": "error", "state": "UNAVAILABLE", "reason_code": "SHIFT_RANGE_TOO_LONG",
                "message": (f"Shift-wise {metric} is calculated shift by shift from FactoryDB records, which is "
                            f"limited to {max_days()} days per request (this request has {len(days)}). Please choose "
                            f"a shorter period, for example the last {max_days()} days."),
                "data": {"machine_id": machine_id, "machine_name": m.machine_name, "max_days": max_days()}}
    rows = repo.shift_rows()
    if not rows:
        return {"status": "error", "state": "UNAVAILABLE", "reason_code": "NO_SHIFT_CONFIGURATION",
                "message": "No enabled shifts are configured in FactoryDB, so shift-wise results cannot be produced."}
    definitions = factory_data_shifts.shifts_from_rows(rows)
    now = svc._now() if getattr(svc, "_now", None) else datetime.now()
    try:
        bounds = repo.machine_history_bounds(machine_id) if hasattr(repo, "machine_history_bounds") else None
    except Exception:
        bounds = None
    first_record = bounds.get("min") if bounds and bounds.get("status") == "OK" else None
    if bounds is not None and bounds.get("status") == "NO_ROWS":
        return {"status": "no_data", "state": "NO_DATA", "reason_code": "NO_ROWS",
                "message": f"{m.machine_name} has no recorded history, so shift-wise {metric} cannot be established "
                           "(missing data, not zero).", "data": {"machine_id": machine_id, "machine_name": m.machine_name}}

    windows = [(d, w) for d in days for w in factory_data_shifts.resolve_shift_windows(definitions, d)]
    try:
        exists = (repo.history_rows_exist_many(machine_id, [w.window() for _, w in windows])
                  if hasattr(repo, "history_rows_exist_many")
                  else [repo.history_rows_exist(machine_id, w.window()) for _, w in windows])
    except Exception as exc:
        return {"status": "error", "state": "ERROR", "reason_code": "SOURCE_READ_FAILED",
                "message": "Shift coverage could not be read: " + str(getattr(exc, "public_message", exc))[:200]}

    # Evaluate every recorded shift window's FactoryDB daily-view rows concurrently up front (exactly the windows the
    # calculations below ask for: a running shift is cut at the same "now"), instead of one after another.
    if family in ("oee", "downtime") and hasattr(repo, "prefetch_windows"):
        from factory_data.window import TimeWindow as _TW
        pairs = []
        for (day, win), has_rows in zip(windows, exists):
            if has_rows and win.start < now:
                pairs.append((machine_id, win.window() if win.end <= now else _TW(win.start, now)))
        try:
            repo.prefetch_windows(pairs)
        except Exception:
            _log.warning("Prefetch failed; falling back to reading each window separately", exc_info=True)
        if hasattr(repo, "prefetch_days_with_rows"):
            try:                                     # one statement instead of one coverage probe per shift
                repo.prefetch_days_with_rows(machine_id, [w for _, w in pairs])
            except Exception:
                _log.warning("Coverage prefetch failed; coverage is checked per shift", exc_info=True)

    occurrences: List[Dict[str, Any]] = []
    totals: Dict[int, Dict[str, Any]] = {}
    warnings: List[str] = [BOUNDARY_NOTE]
    for (day, win), has_rows in zip(windows, exists):
        state = classify_shift(win.start, win.end, has_rows, now, first_record)
        row = {"date": day.isoformat(), "shift_id": win.shift_id, "shift": win.name,
               "start": win.start.isoformat(sep=" "), "end": win.end.isoformat(sep=" "), "state": state,
               "in_progress": state == "SUCCESS" and win.end > now}
        agg = totals.setdefault(win.shift_id, {"shift_id": win.shift_id, "shift": win.name, "covered": 0,
                                               "no_data": 0, "not_started": 0, "outside_history": 0,
                                               "in_progress": False, "pool": _empty_pool(),
                                               "downtime_seconds": 0, "recorded_seconds": 0, "failed": 0})
        if state != "SUCCESS":
            agg[{"NO_DATA": "no_data", "NOT_STARTED": "not_started",
                 "OUTSIDE_RECORDED_HISTORY": "outside_history"}[state]] += 1
            occurrences.append(row)
            continue
        w = win.window()
        if family == "oee":
            res = factory_data_oee.get_oee(repo, machine_id, w, now=lambda: now)
            d = res.data or {}
            ins = d.get("inputs_seconds") or {}
            if res.status not in (Status.SUCCESS, Status.PARTIAL) or d.get("oee_pct") is None and \
                    d.get("availability_pct") is None:
                row.update(state="UNAVAILABLE", reason=res.reason_code or res.status.value)
                agg["failed"] += 1
            else:
                row.update(oee=d.get("oee_pct"), availability=d.get("availability_pct"),
                           performance=d.get("performance_pct"), quality=d.get("quality_pct"),
                           utilization=d.get("utilisation_pct"),
                           parts=d.get("part_count_total"), rejected=d.get("rejected_count"))
                occ = _empty_pool()
                for key, src in (("at", "AT"), ("pt", "PT"), ("ct", "CT"), ("ot", "OT"), ("tgit", "TGIT"),
                                 ("tsit", "TSIT"), ("sop", "SOP")):
                    occ[key] = float(ins.get(src) or 0)
                occ["parts"] = float(d.get("part_count_total") or 0)
                occ["rejected"] = float(d.get("rejected_count") or 0)
                occ["downtime"] = float(ins.get("downtime") or 0)      # idle + alarm seconds behind availability
                occ["perf_calc"] = d.get("oee_perf_calc")
                _add_pool(agg["pool"], occ)
                row["_pool"] = occ
                agg["covered"] += 1
                if d.get("performance_basis_missing"):
                    # per occurrence only; the pooled shift is judged from its pooled SOP below
                    row["performance_basis_missing"] = True
        elif family == "downtime":
            eff = w if win.end <= now else type(w)(w.start, now)
            res = factory_data_downtime.get_downtime(repo, machine_id, eff)
            d = res.data or {}
            if res.status not in (Status.SUCCESS, Status.PARTIAL) or "total_downtime_seconds" not in d:
                row.update(state="UNAVAILABLE", reason=res.reason_code or res.status.value)
                agg["failed"] += 1
            else:
                row.update(downtime_minutes=round(d["total_downtime_seconds"] / 60.0, 2),
                           top_reason=(d.get("reasons") or [{}])[0].get("name") if d.get("reasons") else None)
                agg["downtime_seconds"] += int(d["total_downtime_seconds"])
                row["_value"] = int(d["total_downtime_seconds"])
                agg["recorded_seconds"] += int(d.get("recorded_seconds") or 0)
                agg["covered"] += 1
        else:  # rejection: FactoryDB's own shift attribution on each entry
            res = factory_data_rejections.get_rejections(repo, machine_id, w, shift_id=win.shift_id)
            d = res.data or {}
            if res.status == Status.NO_DATA:
                row.update(rejected=None, note="no rejection entries")
                agg.setdefault("entries_absent", 0)
                agg["entries_absent"] += 1
                agg["covered"] += 1
            elif res.status not in (Status.SUCCESS, Status.PARTIAL):
                row.update(state="UNAVAILABLE", reason=res.reason_code or res.status.value)
                agg["failed"] += 1
            else:
                row["rejected"] = d.get("total_rejected")
                row["_value"] = int(d.get("total_rejected") or 0)
                agg["rejected"] = agg.get("rejected", 0) + int(d.get("total_rejected") or 0)
                agg["covered"] += 1
        agg["in_progress"] = agg["in_progress"] or row["in_progress"]
        occurrences.append(row)

    shift_rows = []
    for sid in sorted(totals):
        t = totals[sid]
        out = {k: t[k] for k in ("shift_id", "shift", "covered", "no_data", "not_started", "outside_history",
                                 "in_progress", "failed")}
        if family == "oee":
            if t["covered"]:
                pooled = _oee_from_pool(t["pool"])
                # FactoryDB lists shift occurrences and averages their percentages plainly; the pooled value
                # (all occurrences' inputs combined) is kept for the details
                means = _plain_means(o for o in occurrences if o["shift_id"] == sid and "_pool" in o)
                out.update(means or pooled)
                out["pooled"] = pooled
            else:
                out.update({"oee": None, "availability": None, "performance": None, "quality": None,
                            "utilization": None})
            if t["covered"]:
                # the same pooled counts behind quality, so a question about rejections per shift is answered too
                parts, rejected = t["pool"]["parts"], t["pool"]["rejected"]
                out["parts"], out["rejected"] = parts, rejected
                out["downtime_minutes"] = round(t["pool"].get("downtime", 0.0) / 60.0, 2)
                out["rejection_rate"] = round(rejected / parts * 100.0, 2) if parts else None
            if t["covered"] and _performance_basis_missing(t["pool"]):
                out["performance_basis_missing"] = True
        elif family == "downtime":
            out["downtime_minutes"] = round(t["downtime_seconds"] / 60.0, 2) if t["covered"] else None
        else:
            out["rejected"] = t.get("rejected") if t["covered"] else None
            if t["covered"] and not t.get("rejected") and t.get("entries_absent") == t["covered"]:
                out["rejected"] = None
                out["note"] = "no rejection entries recorded"
        shift_rows.append(out)
    common = _common_days(family, shift_rows, occurrences)
    overall = (_plain_means(o for o in occurrences if "_pool" in o and not o.get("in_progress"))
               if family == "oee" else None)
    for row in occurrences:
        row.pop("_pool", None)
        row.pop("_value", None)
    out = _finish(machine_id, m, start, end, metric, shift_rows, occurrences, warnings)
    if common:
        out.setdefault("data", {})["common_days"] = common
    if overall:
        # FactoryDB's shift-wise OEE report banner: plain mean over every listed shift occurrence
        out.setdefault("data", {})["average_over_occurrences"] = {
            **overall, "occurrences": sum(1 for o in occurrences if o.get("oee") is not None
                                          and not o.get("in_progress"))}
    return out


def _add_pool(pool, occ):
    for k in ("at", "pt", "ct", "ot", "tgit", "tsit", "sop", "parts", "rejected", "downtime"):
        pool[k] = pool.get(k, 0.0) + occ.get(k, 0.0)
    pool["perf_calc"] = occ["perf_calc"] if pool["perf_calc"] is None else pool["perf_calc"]


def _common_days(family, shift_rows, occurrences):
    """Fair shift comparison basis: the production days on which EVERY configured shift has completed with records.

    The same FactoryDB values, re-pooled over only those days, so no shift is compared over more (or fewer)
    production days than another; in-progress and not-started shifts are excluded. None when no such day exists."""
    ids = {r["shift_id"] for r in shift_rows}
    by_day = {}
    for r in occurrences:
        by_day.setdefault(r["date"], []).append(r)
    days = sorted(d for d, rows in by_day.items()
                  if {r["shift_id"] for r in rows if r["state"] == "SUCCESS" and not r["in_progress"]
                      and ("_pool" in r or "_value" in r)} == ids)
    if not days:
        return None
    values = {}
    for sid in ids:
        rows = [r for d in days for r in by_day[d] if r["shift_id"] == sid]
        if family == "oee":
            pool = _empty_pool()
            for r in rows:
                _add_pool(pool, r["_pool"])
            pooled = _oee_from_pool(pool)
            values[sid] = dict(_plain_means(rows) or pooled)
            values[sid]["pooled"] = pooled
            if _performance_basis_missing(pool):
                values[sid]["performance_basis_missing"] = True
        elif family == "downtime":
            values[sid] = {"downtime_minutes": round(sum(r["_value"] for r in rows) / 60.0, 2)}
        else:
            values[sid] = {"rejected": sum(r["_value"] for r in rows)}
    names = {r["shift_id"]: r["shift"] for r in shift_rows}
    return {"days": days, "day_count": len(days),
            "shifts": [{"shift_id": sid, "shift": names[sid], **values[sid]} for sid in sorted(ids)]}


def from_production_screen(result: Dict[str, Any]) -> Dict[str, Any]:
    """Shift-wise production in the same shape, from the existing Production-screen calculation's shift totals."""
    data = result.get("data") or {}
    machines = data.get("machines") or []
    if not machines:
        return result
    m = machines[0]
    rows = [{"shift_id": t["shift_id"], "shift": t["shift"], "covered": t.get("covered_days", 0),
             "no_data": t.get("missing_days", 0), "not_started": t.get("not_started_days", 0),
             "outside_history": t.get("outside_history_days", 0), "in_progress": t.get("in_progress", False),
             "failed": 0, "production": t["production"] if t.get("covered_days") else None}
            for t in m.get("shift_totals") or []]
    occurrences = [{"date": r["date"], "shift_id": r["shift_id"], "shift": r["shift"], "start": r["start"],
                    "end": r["end"], "state": r["state"], "in_progress": r.get("in_progress", False),
                    "production": r.get("production")} for r in m.get("daily_data") or []]

    class _M:
        machine_name = m.get("machine_name") or m.get("machine_id")
    out = _finish(m["machine_id"], _M, date.fromisoformat(data["start_date"]), date.fromisoformat(data["end_date"]),
                  "production", rows, occurrences, [])
    out["data"]["method"] = "FactoryDB Production screen per configured shift"
    # Same fair basis as the other shift metrics: production days on which every shift completed with records.
    ids = {r["shift_id"] for r in rows}
    by_day = {}
    for r in occurrences:
        by_day.setdefault(r["date"], []).append(r)
    days = sorted(d for d, rs in by_day.items()
                  if {r["shift_id"] for r in rs if r["state"] == "SUCCESS" and not r["in_progress"]
                      and r.get("production") is not None} == ids)
    if days and ids:
        names = {r["shift_id"]: r["shift"] for r in rows}
        totals = {sid: sum(r["production"] for d in days for r in by_day[d] if r["shift_id"] == sid) for sid in ids}
        out["data"]["common_days"] = {"days": days, "day_count": len(days),
                                      "shifts": [{"shift_id": sid, "shift": names[sid], "production": totals[sid]}
                                                 for sid in sorted(ids)]}
    out["warnings"] = list(dict.fromkeys((result.get("warnings") or []) + out.get("warnings", [])))
    return out


PLANT_MAX_DAYS = 7      # a plant-wide shift result evaluates every machine's shifts (~9 s per machine-week)


def calculate_plant(svc, machine_ids: List[str], start: date, end: date, metric: str,
                    user_id=None) -> Dict[str, Any]:
    """Shift-wise result for several machines (the plant): each machine's own shift result (``calculate`` /
    ``from_production_screen``, unchanged), combined per configured shift.

    * OEE, availability, performance, quality: plain mean over the machines that have a value for that shift - the
      same rule as FactoryDB's plant OEE (OEEController shiftwiseaverage). Machines without records for a shift are left
      out of that shift's mean, never counted as zero.
    * Downtime, rejections, production: sum over the machines that have a value for that shift.
    Machines are evaluated concurrently on their own read-only connections (factory_data.production_screen._machine_parts).
    """
    from types import SimpleNamespace
    from factory_data.production_screen import _machine_parts

    metric = metric if metric in SUPPORTED_METRICS else "oee"
    family = "oee" if metric in OEE_FAMILY else metric
    ids = sorted(dict.fromkeys(machine_ids or []))
    if not ids:
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "MISSING_MACHINE",
                "message": "No authorized machines are available for a plant-wide shift result."}
    n_days = (end - start).days + 1
    if n_days > PLANT_MAX_DAYS:
        return {"status": "error", "state": "UNAVAILABLE", "reason_code": "PLANT_SHIFT_RANGE_TOO_LONG",
                "message": (f"Plant-wide shift-wise {metric} evaluates every machine's shifts, so it is limited to "
                            f"{PLANT_MAX_DAYS} days (this request has {n_days}). Choose a shorter period, or ask "
                            f"for one machine (up to {max_days()} days).")}
    names = {m.machine_id: m.machine_name for m in svc.repo.list_machines()}
    if family == "production":
        from factory_data.production_screen import calculate as production_calculate
        prod = production_calculate(user_id, ids, start.isoformat(), end.isoformat())
        pdata = prod.get("data") or {}
        per_machine = []
        for m in pdata.get("machines") or []:
            one = dict(prod, data=dict(pdata, machines=[m]))
            per_machine.append((m.get("machine_id"), from_production_screen(one)))
    else:
        now_fn = getattr(svc, "_now", None)

        def machine_part(mid, repo):
            return calculate(SimpleNamespace(repo=repo, _now=now_fn), mid, start, end, metric)
        per_machine = list(_machine_parts(svc.repo, ids, machine_part))

    value_key = {"downtime": "downtime_minutes", "rejection": "rejected"}.get(metric, metric)
    comps = OEE_FAMILY if family == "oee" else (value_key,)
    by_shift: Dict[int, Dict[str, Any]] = {}
    occurrences, without, machines_with = [], [], []
    every_machine_comparable = True
    for mid, res in per_machine:
        d = (res or {}).get("data") or {}
        name = d.get("machine_name") or names.get(mid, mid)
        shifts = d.get("shifts") or []
        if not any(s.get(value_key) is not None for s in shifts):
            without.append(name)
            continue
        machines_with.append(name)
        every_machine_comparable = every_machine_comparable and bool(d.get("comparable"))
        for s in shifts:
            a = by_shift.setdefault(s["shift_id"], {"shift_id": s["shift_id"], "shift": s["shift"], "covered": 0,
                                                    "no_data": 0, "not_started": 0, "outside_history": 0,
                                                    "failed": 0, "in_progress": False, "machines": 0,
                                                    "values": {k: [] for k in comps}})
            for k in ("covered", "no_data", "not_started", "outside_history", "failed"):
                a[k] += int(s.get(k) or 0)
            a["in_progress"] = a["in_progress"] or bool(s.get("in_progress"))
            if s.get(value_key) is not None:
                a["machines"] += 1
                for k in comps:
                    if s.get(k) is not None:
                        a["values"][k].append(float(s[k]))
            occurrences.append({"machine": name, "shift": s["shift"],
                                **{k: s.get(k) for k in comps},
                                "recorded occurrences": s.get("covered"), "without records": s.get("no_data")})
    shift_rows = []
    for sid in sorted(by_shift):
        a = by_shift[sid]
        row = {k: a[k] for k in ("shift_id", "shift", "covered", "no_data", "not_started", "outside_history",
                                 "failed", "in_progress")}
        row["machines_with_values"] = a["machines"]
        for k in comps:
            vals = a["values"][k]
            row[k] = (None if not vals else
                      round(sum(vals) / len(vals), 2) if family == "oee" else round(sum(vals), 2))
        shift_rows.append(row)
    # comparable only when every counted machine has a value for every shift and each machine's own result is complete
    comparable = (bool(shift_rows) and every_machine_comparable
                  and all(r["machines_with_values"] == len(machines_with) for r in shift_rows))
    data = {"machine_id": None, "machine_name": f"the plant ({len(machines_with)} machines)", "scope": "plant",
            "machine_ids": ids, "metric": metric, "value_key": value_key, "start_date": start.isoformat(),
            "end_date": end.isoformat(), "shifts": shift_rows, "occurrences": occurrences, "comparable": comparable,
            "machines_without_records": without,
            "method": ("Each machine's FactoryDB shift OEE, then the plain mean over machines per shift (FactoryDB plant "
                       "rule)" if family == "oee" else
                       f"Each machine's FactoryDB shift {metric}, summed over machines per shift")}
    warnings = [BOUNDARY_NOTE]
    if without:
        warnings.append(f"{len(without)} machine(s) have no shift {metric} records in this period and are left out "
                        "(not counted as zero): " + ", ".join(without) + ".")
    if not comparable and machines_with:
        warnings.append("Not every machine has records for every shift, so the shifts are not compared over the same "
                        "machines; values cover the recorded shifts only.")
    if not machines_with:
        return {"status": "no_data", "state": "NO_DATA", "reason_code": "NO_SHIFT_DATA",
                "message": f"No machine has shift {metric} records in this period (missing data, not zero).",
                "data": data, "warnings": warnings}
    return {"status": "success" if comparable else "partial", "state": "SUCCESS" if comparable else "PARTIAL",
            "reason_code": None if comparable else "SHIFT_COVERAGE_INCOMPLETE",
            "message": "" if comparable else "Some machines or shifts have no records; values cover recorded shifts only.",
            "data": data, "warnings": warnings}


def _finish(machine_id, m, start, end, metric, shift_rows, occurrences, warnings):
    value_key = {"downtime": "downtime_minutes", "rejection": "rejected"}.get(metric, metric)
    gaps = sum(r["no_data"] + r["failed"] for r in shift_rows)
    outside = sum(r["outside_history"] for r in shift_rows)
    with_values = [r for r in shift_rows if r.get(value_key) is not None]
    complete = bool(with_values) and gaps == 0 and outside == 0 and len(with_values) == len(shift_rows)
    data = {"machine_id": machine_id, "machine_name": m.machine_name, "metric": metric, "value_key": value_key,
            "start_date": start.isoformat(), "end_date": end.isoformat(), "shifts": shift_rows,
            "occurrences": occurrences, "comparable": complete,
            "method": ("FactoryDB OEE block per configured shift window; several days pool the shift's inputs"
                       if metric in OEE_FAMILY else
                       "FactoryDB downtime per configured shift window (sum of seconds)" if metric == "downtime" else
                       "FactoryDB rejection entries by their recorded shift")}
    if not with_values:
        return {"status": "no_data", "state": "NO_DATA", "reason_code": "NO_SHIFT_DATA",
                "message": (f"No configured shift of {m.machine_name} has {metric} records in this period "
                            "(missing data, not zero)."), "data": data, "warnings": warnings}
    if gaps or outside:
        warnings.append(f"{gaps} shift occurrence(s) inside the recorded history have no usable records"
                        + (f" and {outside} lie before the machine's first record" if outside else "")
                        + "; they are left out, not counted as zero.")
    if any(r["in_progress"] for r in shift_rows):
        warnings.append("The current shift is still running; its values cover the time up to now.")
    return {"status": "success" if complete else "partial", "state": "SUCCESS" if complete else "PARTIAL",
            "reason_code": None if complete else "SHIFT_COVERAGE_INCOMPLETE",
            "message": "" if complete else "Some shift occurrences have no records; shift values cover recorded "
                                           "occurrences only.",
            "data": data, "warnings": warnings}
