"""Answers for FactoryDB part-wise OEE, operator-wise OEE and the machine-recorded Work Order report
(analytics_engine.get_part_wise_oee / get_operator_wise_oee / get_work_order_production).

The values are FactoryDB's report values. The answer states them in sentences; the rows themselves are the data table
shown under the answer, so they are not repeated as a table in the text."""
from __future__ import annotations

from typing import Any, Dict, List

from llm.answer_builder import (_fmt_date, _fmt_num, _fmt_pct, and_list, join, limitations_block, period_text)

_NA = ("NA", "", "-", "NONE")


def _hms(seconds) -> str:
    try:
        s = int(seconds or 0)
    except (TypeError, ValueError):
        return "-"
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _filters_text(data: Dict[str, Any]) -> str:
    labels = {"product_id": "product", "work_order_id": "work order", "operator_id": "operator", "program": "program"}
    parts = [f"{labels.get(k, k)} {v}" for k, v in (data.get("filters") or {}).items() if v]
    return f" ({', '.join(parts)})" if parts else ""


SENTENCE_ROWS = 6          # up to this many rows are written out; more are summarised (all rows are in the table)


def _row_text(r: Dict[str, Any], op: bool) -> str:
    who = f"operator {r.get('operator_id')}, " if op else ""
    what = f"{r.get('program')}" + ("" if str(r.get("product_id")).upper() in _NA else f" / product {r.get('product_id')}")
    return (f"shift {r.get('shift')} ({who}{what}) {_fmt_pct(r.get('oee'))}, "
            f"{_fmt_num(r.get('output'))} part{'' if r.get('output') == 1 else 's'}")


def breakdown_oee_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str) -> str:
    """FactoryDB part-wise (OeeType 2) or operator-wise (OeeType 3) OEE in sentences; the report rows are the data
    table under the answer (dashboard/charts.py build_detail_table), so they are not repeated here."""
    by = data.get("by")
    op = by == "operator"
    name = data.get("machine_name") or data.get("machine_id")
    when = period_text(data.get("start_date"), data.get("end_date"))
    rows, days = data.get("rows") or [], data.get("days") or []
    head = f"**{'Part-wise' if by == 'part' else 'Operator-wise'} OEE of {name}**{_filters_text(data)} {when}"
    body: List[str] = []
    details, limits = [], []
    if not rows:
        return join(head + ": no rows were recorded for this period.")
    if by == "part" and data.get("granularity") != "shift" and days and "shift_oee" in days[0]:
        # FactoryDB's part-wise report, date option: a Total OEE per production day
        if len(days) == 1:
            d = days[0]
            headline = (head + f": **Total OEE {_fmt_pct(d['total_oee'])}** ("
                        + ", ".join(f"shift {sh} {_fmt_pct(v)}" for sh, v in d["shift_oee"].items())
                        + f"), {_fmt_num(d.get('output'))} parts.")
        else:
            headline = head + f": **Average OEE {_fmt_pct(data.get('average_oee'))}** over {len(days)} days."
            shown = days[:SENTENCE_ROWS * 2]
            body.append("Total OEE per day: " + and_list([f"{_fmt_date(d['date'])} {_fmt_pct(d['total_oee'])}"
                                                          for d in shown])
                        + (f", and {len(days) - len(shown)} more day(s)" if len(days) > len(shown) else "") + ".")
        method = ("each shift's OEE is the plain average of its part rows; the day's Total OEE is the sum of the "
                  "shift OEEs divided by the number of configured shifts (a shift without rows counts as 0%), as "
                  "FactoryDB's part-wise OEE report (date option) calculates it")
    else:
        headline = head + f": **Average OEE {_fmt_pct(data.get('average_oee'))}** ({len(rows)} row(s))."
        if len(rows) <= SENTENCE_ROWS:
            listed = and_list([_row_text(r, op) for r in rows])
            body.append(listed[:1].upper() + listed[1:] + ".")
        else:
            best = max(rows, key=lambda r: r.get("oee") or 0)
            worst = min(rows, key=lambda r: r.get("oee") or 0)
            body.append(f"Highest: {_row_text(best, op)}. Lowest: {_row_text(worst, op)}.")
        method = ("per day, the plain average of the matching shift rows" + (" of each operator" if op else "")
                  + " (FactoryDB style)")
        if op and days:
            details.append("Per operator and day (plain average of each operator's rows; not a FactoryDB screen "
                           "value): " + and_list([f"{_fmt_date(d['date'])} operator {d.get('operator_id')} "
                                                  f"{_fmt_pct(d['total_oee'])}" for d in days]) + ".")
    body.append("Every row is in the table below.")
    details.append(f"_Method: {method}. Each row is FactoryDB's OEE for one shift" + (", operator" if op else "")
                   + " and program: availability = (power - general invalid - special invalid) / (power - special "
                   "invalid); performance = parts x std cycle time / (power - general invalid - special invalid); "
                   "quality = (parts x yield - rejected) / (parts x yield)._")
    if data.get("performance_basis_missing_rows"):
        limits.append(f"{data['performance_basis_missing_rows']} row(s) have no usable standard cycle time (std cycle "
                      "time 'NA'), so their performance and OEE are 0% - a configuration gap, not measured zero.")
    if op and any(str(r.get("operator_id")).upper() in _NA for r in rows):
        limits.append("Rows with operator 'NA' are periods without a logged-in operator.")
    return join(headline, " ".join(body), limitations_block(limits, details))


def part_cycle_summary(records: List[Dict[str, Any]]) -> str:
    """Summary of FactoryDB Part Count Query rows (one per produced part): actual cycle (Duration) against the
    recorded std cycle time. The full list is the Data table / Excel export."""
    from factory_data.oee import parse_std_cycle_seconds
    parts = [r for r in records or [] if r.get("duration") is not None]
    if not parts:
        return ""
    durations = [int(r["duration"]) for r in parts]
    text = (f"**Part list (FactoryDB Part Count Query):** {len(parts)} part(s); actual cycle time (Duration) averages "
            f"**{_hms(sum(durations) / len(durations))}** (shortest {_hms(min(durations))}, longest "
            f"{_hms(max(durations))}).")
    with_std = [(r, parse_std_cycle_seconds(str(r.get("standard_cycle_time")))) for r in parts]
    with_std = [(r, s) for r, s in with_std if s > 0]
    if with_std:
        slower = [(r, s) for r, s in with_std if int(r["duration"]) > s]
        stds = sorted({str(r.get("standard_cycle_time")) for r, _ in with_std})
        text += (f" {len(with_std)} part(s) have a std cycle time ({', '.join(stds)}): **{len(slower)}** took longer "
                 f"than it and {len(with_std) - len(slower)} were within it.")
        worst = sorted(slower, key=lambda rs: int(rs[0]["duration"]) - rs[1], reverse=True)[:3]
        if worst:
            text += " Slowest: " + and_list([
                f"{_fmt_date(r.get('date'))} shift {r.get('shift')} part {r.get('partcount')} "
                f"({_hms(r['duration'])} vs {_hms(s)})" for r, s in worst]) + "."
    na = len(parts) - len(with_std)
    if na:
        text += (f" {na} part(s) have no std cycle time (std cycle time 'NA'), so they are not compared.")
    return text + " The full part list is in the Data table and the Excel export."


def work_order_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str) -> str:
    """FactoryDB Work Order report (Utility.GenerateWorkOrderDetails) per day or shift."""
    name = data.get("machine_name") or data.get("machine_id")
    when = period_text(data.get("start_date"), data.get("end_date"))
    rows = data.get("rows") or []
    shift_view = data.get("granularity") == "shift"
    # 24 Nov 2026: a bold answer and one short paragraph (per-shift totals), not every run spelled out - the runs,
    # with their expected quantity and achievement, are in the table
    totals: Dict[tuple, int] = {}
    for r in rows:
        k = (str(r.get("product_id")), str(r.get("work_order_id")))
        totals[k] = totals.get(k, 0) + int(r.get("actual_qty") or 0)
    total = sum(totals.values())
    parts = f"{_fmt_num(total)} part{'' if total == 1 else 's'}"
    if len(totals) == 1:
        (product, wo), = totals
        # the product and work order are named here, so a product / work order filter is not repeated
        headline = (f"**{name} produced {parts} of product {product} {when}** (work order {wo}), as recorded by "
                    f"the machine.")
        body = []
    else:
        headline = (f"**{name} produced {parts} across {len(totals)} work orders {when}**, as recorded by the "
                    f"machine{_filters_text(data)}.")

        def wo_text(p, wo, q):
            if wo.upper() in _NA and p.upper() in _NA:
                return f"{_fmt_num(q)} without a recorded work order"
            return f"{_fmt_num(q)} for work order {wo} (product {p})"
        body = ["By work order: " + and_list([wo_text(p, wo, q) for (p, wo), q in totals.items()]) + "."]
    if shift_view:
        by_shift: Dict[str, int] = {}
        for r in rows:
            by_shift[str(r.get("shift"))] = by_shift.get(str(r.get("shift")), 0) + int(r.get("actual_qty") or 0)
        body.append("By shift, " + and_list([f"shift {s} produced {_fmt_num(q)}" for s, q in by_shift.items()]) + ".")
    if len(rows) == 1:
        r = rows[0]
        body.append(f"That is {_fmt_num(r.get('actual_qty'))} of {_fmt_num(r.get('expected_qty'))} expected parts, an "
                    f"achievement of {_fmt_pct(r.get('achievement_pct'))}.")
    else:
        body.append(f"The {len(rows)} runs, with expected quantity and achievement for each, are in the table below.")
    table = " ".join(body)
    limits = []
    if any(str(r.get("work_order_id")).upper() in _NA for r in rows):
        limits.append("Rows with work order / product 'NA' are production without a work order recorded by the machine.")
    details = ["These are the work orders the machine recorded (N1 product, N2 work order), not ERP production "
               "orders; for ERP order progress ask about production orders or tasks.",
               "_Method: FactoryDB Work Order report - per production day (or shift), each run of the same product, "
               "work order and operator with power/operation time, load/unload (M3) and setting (M2) time; actual "
               "cycle = (operation + load/unload) / parts, expected qty = (operation + load/unload) / std cycle, "
               "achievement = parts / expected qty; quantities x yield coefficient, rounded up._"]
    return join(headline, table, limitations_block(limits, details))
