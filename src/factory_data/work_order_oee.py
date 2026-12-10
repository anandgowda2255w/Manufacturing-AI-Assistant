"""FactoryDB part-wise OEE, operator-wise OEE and the Work Order (production analysis) report.

Ports, rule for rule, of FactoryDB Web API code (5_7 DayWiseView branch):

* Part-wise OEE      OeeUtilController.SubmitMethod, OeeType 2 (options 1 = date, 2 = shift)
* Operator-wise OEE  OeeUtilController.SubmitMethod, OeeType 3 (FactoryDB's date and shift options both list one
                     row per shift, operator and program)
* Work Order report  WorkOrderController.SubmitMethod -> Utility.GenerateWorkOrderDetails (per production day)

Source rows: ``repo.work_order_rows`` (DBConnection.GetWorkOrderQuery kinds 2 / 3 / 1); downtime per part row:
``repo.work_order_downtime`` (GetWorkOrderMacroDetails, idle status '12' for the row's product and work order
between the row's first and last timestamp); rejections: ``repo.rejection_total_program``
(GetRejetedCountProgramWise, per program over the SHIFT window).

Per part / operator row (FactoryDB):
    tpct_yield   = ceil(tpct * yieldcoefficient)
    TGIT / TSIT  = idle seconds of downtime type 2 / 3 (codes not in downtimesettings are pooled into '999')
    availability = (PT - TGIT - TSIT) / (PT - TSIT)                         (0 when the divisor is 0)
    performance  = tpct * std cycle seconds / (PT - TGIT - TSIT)             (NaN/Inf -> 0)
                 = OT / PT when scriptsettings.oeeperfcalc == 1
    quality      = 1 when tpct_yield == 0, else (tpct_yield - rejected) / tpct_yield
    OEE          = availability * performance * quality

Part-wise, date option: a shift's OEE is the PLAIN mean of its part rows; the day's Total OEE is the sum of the
shift OEEs divided by the number of configured shifts (a shift without rows counts as 0 %).
Operator-wise by day (MFGAI extension, FactoryDB style): the plain mean of that operator's rows on that day.

FactoryDB quirks kept on purpose (documented, not "fixed"):
* Downtime of a part row is matched on product + work order only, not program, so rows sharing a product and
  work order (e.g. 'NA'/'NA') see the same idle seconds inside their own time span.
* An unknown downtime code OVERWRITES a configured '999' entry with the running total of unknown codes.
* The date option's 'Downtime 1..5' are the first five codes in order of appearance, not the five largest
  (FactoryDB sorts the list but prints the unsorted one).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from factory_data import shifts as factory_data_shifts
from factory_data.dotnet_compat import dotnet_round, js_to_fixed2
from factory_data.oee import parse_std_cycle_seconds
from factory_data.window import TimeWindow

SOURCE = "FactoryDB OeeUtilController (OeeType 2/3) and WorkOrderController"
OTHERS_CODE = "999"


def _long(v) -> int:
    """Utility.ConvertToLong: null/failure -> 0, otherwise Convert.ToInt64 (half to even)."""
    try:
        return 0 if v is None else int(round(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _clean(x: float) -> float:
    return 0.0 if (x is None or math.isnan(x) or math.isinf(x)) else x


def _pct(x: float) -> float:
    """Utility.GetDoubleValue(x * 100, 2) as a number ("0" for NaN / 0)."""
    x = _clean(x)
    return 0.0 if x == 0 else dotnet_round(x * 100.0, 2)


def downtime_entries(macro: Sequence[tuple], settings) -> List[Dict[str, Any]]:
    """The _dtCode list FactoryDB builds from GetWorkOrderMacroAnalysis rows (quirks included)."""
    by_code = {s.code: s for s in settings}
    others = by_code.get(OTHERS_CODE)
    entries: List[Dict[str, Any]] = []
    other_total = 0
    for code, seconds in macro:
        s = by_code.get(str(code))
        if s is not None:
            entries.append({"code": s.code, "name": s.name, "seconds": int(seconds), "type": s.type})
            continue
        other_total += int(seconds)
        existing = next((e for e in entries if e["code"] == OTHERS_CODE), None)
        if existing is None:
            entries.append({"code": OTHERS_CODE, "name": others.name if others else "Others",
                            "seconds": other_total, "type": others.type if others else 1})
        else:
            existing["seconds"] = other_total
    return entries


def _top5(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(e) for e in sorted(entries, key=lambda e: e["seconds"], reverse=True)[:5]]


def row_oee(repo, m, row: Dict[str, Any], shift_window: TimeWindow, settings_list, perf_calc: int) -> Dict[str, Any]:
    """One part / operator row of OeeUtilController (OeeType 2 and 3)."""
    tpt, tot, tpct_raw = _long(row["tpt"]), _long(row["tot"]), _long(row["tpct"])
    yield_c = float(row.get("yield_coefficient") or 0)
    tpct = int(math.ceil(tpct_raw * yield_c))
    std = parse_std_cycle_seconds(str(row.get("std_cycle_time")))
    macro = repo.work_order_downtime(m, TimeWindow(row["start"], row["end"]), str(row["product_id"]),
                                     str(row["work_order_id"]))
    entries = downtime_entries(macro, settings_list)
    tgit = sum(e["seconds"] for e in entries if e["type"] == 2)
    tsit = sum(e["seconds"] for e in entries if e["type"] == 3)
    temp, temp1 = tpt - tgit - tsit, tpt - tsit
    availability = 0.0 if temp1 == 0 else _clean(temp / temp1)
    performance = 0.0 if temp == 0 else _clean(tpct_raw * std / temp)
    if perf_calc == 1:
        performance = _clean(tot / tpt) if tpt else 0.0
    rejected = int(repo.rejection_total_program(m.machine_id, str(row["program"]), shift_window))
    quality = 1.0 if tpct == 0 else (tpct - rejected) / tpct
    oee = availability * performance * quality
    return {"program": row.get("program"), "product_id": row.get("product_id"),
            "work_order_id": row.get("work_order_id"), "operator_id": row.get("operator_id"),
            "std_cycle_time": row.get("std_cycle_time"), "start": str(row["start"]), "end": str(row["end"]),
            "availability": _pct(availability), "performance": _pct(performance), "quality": _pct(quality),
            "oee": _pct(oee), "_oee_ratio": _clean(oee), "output": tpct, "rejected": rejected,
            "power_seconds": tpt, "operation_seconds": tot,
            "performance_basis_missing": std == 0 and tpct_raw > 0 and perf_calc != 1,
            "downtimes": _top5(entries), "_top5_objects": _top5(entries)}


def _matches(r: Dict[str, Any], filters: Dict[str, Optional[str]]) -> bool:
    for key, want in filters.items():
        if want and str(r.get(key) or "").strip().lower() != str(want).strip().lower():
            return False
    return True


def _days(start: date, end: date) -> List[date]:
    return [start + timedelta(days=n) for n in range((end - start).days + 1)]


def _shift_defs(repo):
    rows = repo.shift_rows()
    if not rows:
        raise LookupError("No enabled shifts are configured in FactoryDB.")
    return factory_data_shifts.shifts_from_rows(rows)


def _public(r: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in r.items() if not k.startswith("_")}


def part_or_operator_oee(repo, m, start: date, end: date, by: str, granularity: str,
                         filters: Optional[Dict[str, Optional[str]]] = None,
                         now: Optional[datetime] = None) -> Dict[str, Any]:
    """Part-wise (``by='part'``) or operator-wise (``by='operator'``) OEE of one machine.

    Returns {"rows": shift-level rows, "days": day-level summaries, "average_oee": plain mean of the rows}."""
    filters = {k: v for k, v in (filters or {}).items() if v}
    kind = 2 if by == "part" else 3
    defs = _shift_defs(repo)
    settings_list = repo.downtime_settings()
    perf_calc = repo.settings.require_oee_perf_calc()
    now = now or datetime.now()
    rows: List[Dict[str, Any]] = []
    days_out: List[Dict[str, Any]] = []
    for day in _days(start, end):
        windows = factory_data_shifts.resolve_shift_windows(defs, day)
        day_rows: Dict[str, List[Dict[str, Any]]] = {}
        for win in windows:
            if win.start >= now:
                day_rows[win.name] = []
                continue
            sw = win.window()
            occ = []
            for src in repo.work_order_rows(m, sw, kind):
                r = row_oee(repo, m, src, sw, settings_list, perf_calc)
                r.update(date=day.isoformat(), shift=win.name, shift_id=win.shift_id,
                         in_progress=win.end > now)
                occ.append(r)
            day_rows[win.name] = occ
            rows += [r for r in occ if _matches(r, filters)]
        if by == "part" and not filters:
            # OeeType 2, date option: shift OEE = plain mean of the shift's part rows; Total OEE = sum of shift
            # OEEs / number of configured shifts (a shift without rows is 0 %)
            shift_oee, total, listed, seen = {}, 0.0, [], {}
            for win in windows:
                occ = day_rows.get(win.name) or []
                if occ:
                    v = sum(r["_oee_ratio"] for r in occ) / len(occ) * 100.0
                    shift_oee[win.name] = dotnet_round(v, 2)
                    total += v
                    for r in occ:
                        for e in r["_top5_objects"]:
                            if e["code"] in seen:
                                seen[e["code"]]["seconds"] += e["seconds"]
                            else:
                                seen[e["code"]] = dict(e)
                                listed.append(seen[e["code"]])
                else:
                    shift_oee[win.name] = 0.0
            if any(day_rows.values()):
                days_out.append({"date": day.isoformat(), "shift_oee": shift_oee,
                                 "total_oee": dotnet_round(total / len(windows), 2),
                                 "downtimes": [dict(e) for e in listed[:5]],
                                 "output": sum(r["output"] for occ in day_rows.values() for r in occ)})
        else:
            # Part-wise with a filter, and operator-wise: FactoryDB-style plain mean of the matching rows per day
            # (and per operator for operator-wise)
            groups: Dict[Any, List[Dict[str, Any]]] = {}
            for occ in day_rows.values():
                for r in occ:
                    if _matches(r, filters):
                        key = r.get("operator_id") if by == "operator" else None
                        groups.setdefault(key, []).append(r)
            for key, rs in groups.items():
                entry = {"date": day.isoformat(), "rows": len(rs),
                         "total_oee": js_to_fixed2(sum(r["oee"] for r in rs) / len(rs)),
                         "output": sum(r["output"] for r in rs)}
                if by == "operator":
                    entry["operator_id"] = key
                days_out.append(entry)
    average = js_to_fixed2(sum(r["oee"] for r in rows) / len(rows)) if rows else None
    return {"by": by, "granularity": granularity, "rows": [_public(r) for r in rows], "days": days_out,
            "average_oee": average, "row_count": len(rows),
            "performance_basis_missing_rows": sum(1 for r in rows if r["performance_basis_missing"])}


def work_order_production(repo, m, start: date, end: date, granularity: str = "day",
                          filters: Optional[Dict[str, Optional[str]]] = None,
                          now: Optional[datetime] = None) -> Dict[str, Any]:
    """FactoryDB Work Order report (Utility.GenerateWorkOrderDetails) per production day (07:00 -> 07:00 with the
    configured first shift) or, as a MFGAI extension, per configured shift window."""
    filters = {k: v for k, v in (filters or {}).items() if v}
    defs = _shift_defs(repo)
    now = now or datetime.now()
    out: List[Dict[str, Any]] = []
    for day in _days(start, end):
        windows = factory_data_shifts.resolve_shift_windows(defs, day)
        if granularity == "shift":
            spans = [(w.name, w.window()) for w in windows]
        else:
            first = windows[0].start
            spans = [(None, TimeWindow(first, first + timedelta(days=1)))]
        for shift_name, w in spans:
            if w.start >= now:
                continue
            for src in repo.work_order_rows(m, w, 1):
                tpt, tot, tpct = _long(src["tpt"]), _long(src["tot"]), _long(src["tpct"])
                yield_c = float(src.get("yield_coefficient") or 0)
                # a row can start and end at the same moment (one record at a shift boundary, 24 Nov 2026): it holds
                # no time, so no load/unload or setting time - the row and its parts still count
                if src["end"] > src["start"]:
                    span = TimeWindow(src["start"], src["end"])
                    load = int(repo.downtime_seconds_for_code(m, span, "3"))
                    setting = int(repo.downtime_seconds_for_code(m, span, "2"))
                else:
                    load = setting = 0
                std = parse_std_cycle_seconds(str(src.get("std_cycle_time")))
                amct = 0 if tpct == 0 else int((tot + load) / tpct)      # C# long division (truncates)
                expqty = 0 if std == 0 else int((tot + load) / std)
                achievement = 0.0 if expqty == 0 else tpct / expqty * 100.0
                r = {"date": day.isoformat(), "shift": shift_name, "product_id": src["product_id"],
                     "work_order_id": src["work_order_id"], "operator_id": src["operator_id"],
                     "processing_dept_n4": src["n4"], "machine_name_n5": src["n5"],
                     "processing_step_n6": src["n6"], "expected_qty_n8": src["n8"], "n9": src["n9"],
                     "n10": src["n10"], "start": str(src["start"]), "end": str(src["end"]),
                     "power_seconds": tpt, "operation_seconds": tot, "downtime_seconds": tpt - tot,
                     "load_unload_seconds": load, "setting_seconds": setting,
                     "std_cycle_time": src["std_cycle_time"], "std_cycle_seconds": std,
                     "actual_cycle_seconds": amct, "yield_coefficient": yield_c,
                     "expected_qty": int(math.ceil(expqty * yield_c)), "actual_qty": int(math.ceil(tpct * yield_c)),
                     "achievement_pct": _pct(achievement / 100.0)}
                if _matches(r, filters):
                    out.append(r)
    return {"granularity": granularity, "rows": out, "row_count": len(out),
            "actual_qty_total": sum(r["actual_qty"] for r in out)}
