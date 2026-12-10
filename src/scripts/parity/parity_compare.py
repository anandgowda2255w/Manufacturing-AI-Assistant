"""Compare MFGAI results with FactoryDB reference results and produce the parity report.

    python -m scripts.parity.parity_compare mfgai_results.csv factory_data_reference.csv [--context mfgai_context.json]
                                            [--out parity_report.md]

factory_data_reference.csv columns (fill from FactoryDB's OWN output - UI report, API response or export - never from MFGAI):
  scenario_id, category, metric, factory_data_value, factory_data_source, explanation, approved
  (``explanation`` / ``approved`` (yes/no) are for known differences: a difference is only "approved" with explicit approval.)

Rules
-----
* counts and seconds must be EXACT; percentages may differ by at most 0.01 (the 2-decimal display rounding).
* a difference without an explanation is UNEXPLAINED; with an explanation but no approval it is KNOWN - NEEDS APPROVAL;
  only an approved difference is APPROVED DIFFERENCE.
* UNSUPPORTED / NO_DATA / unavailable MFGAI results are NOT COMPARABLE (kept apart from calculation failures).
* "PARITY ESTABLISHED" requires, for each of the five categories, at least one MATCH and no UNEXPLAINED or KNOWN-needs-
  approval row. Anything else prints "PARITY NOT ESTABLISHED" with the reasons.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

CATEGORIES = ("production", "oee", "downtime", "alarms", "setup")
PCT_TOLERANCE = 0.01
NOT_NUMBERS = {"", "none", "null", "n/a", "na"}


def _num(v) -> Optional[float]:
    if v is None:
        return None
    t = str(v).strip().replace("%", "").replace(",", "")
    if t.lower() in NOT_NUMBERS:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def _is_pct(metric: str) -> bool:
    return metric.endswith("_pct")


def classify(mfgai: Dict[str, str], ref: Optional[Dict[str, str]]) -> Tuple[str, str]:
    """(disposition, difference text)."""
    status = mfgai.get("mfgai_status", "")
    if status not in ("SUCCESS", "PARTIAL"):
        return f"NOT COMPARABLE (MFGAI {status}: {mfgai.get('reason_code') or 'n/a'})", ""
    cv = mfgai.get("mfgai_value")
    if str(cv) == "UNSUPPORTED":
        return "NOT COMPARABLE (UNSUPPORTED metric for this machine type)", ""
    if ref is None:
        return "NOT COMPARED (no FactoryDB reference supplied)", ""
    c, d = _num(cv), _num(ref.get("factory_data_value"))
    if c is None and d is None:
        same = str(cv).strip().lower() == str(ref.get("factory_data_value", "")).strip().lower()
        return ("MATCH" if same else "DIFFERENCE-UNEXPLAINED"), "" if same else f"{cv!r} vs {ref.get('factory_data_value')!r}"
    if c is None or d is None:
        diff = f"MFGAI {cv!r} vs FactoryDB {ref.get('factory_data_value')!r}"
        return _difference(ref), diff
    tol = PCT_TOLERANCE if _is_pct(mfgai["metric"]) else 0.0
    delta = c - d
    if abs(delta) <= tol + 1e-9:
        return "MATCH", f"{delta:+g}" if delta else "0"
    return _difference(ref), f"{delta:+g}"


def _difference(ref: Dict[str, str]) -> str:
    if not (ref.get("explanation") or "").strip():
        return "DIFFERENCE-UNEXPLAINED"
    if (ref.get("approved") or "").strip().lower() in ("yes", "y", "true", "1"):
        return "APPROVED DIFFERENCE"
    return "KNOWN DIFFERENCE - NEEDS APPROVAL"


def compare(mfgai_rows: List[Dict[str, str]], ref_rows: List[Dict[str, str]],
            context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    refs = {(r["scenario_id"], r["category"], r["metric"]): r for r in ref_rows}
    out = []
    for c in mfgai_rows:
        ref = refs.get((c["scenario_id"], c["category"], c["metric"]))
        disp, diff = classify(c, ref)
        cfg = ""
        if context:
            mc = (context.get("machines") or {}).get(c["machine_id"]) or {}
            st = context.get("settings") or {}
            cfg = (f"history_type={mc.get('history_type')}, time_calc_type={mc.get('time_calculation_type')}, "
                   f"OeePerfCalc={st.get('oee_perf_calc')}, frequencyinseconds={st.get('frequency_seconds')}, "
                   f"maxdiffpartcount={st.get('max_diff_part_count')}, ignore_alarms={mc.get('ignore_alarms')}")
        out.append({
            "Machine ID": c["machine_id"], "Date/time range": f"{c['start']} -> {c['end']}",
            "Category": c["category"], "Metric": c["metric"], "Relevant configuration": cfg,
            "Inputs / query conditions": (ref or {}).get("factory_data_source", "") or "(FactoryDB source not supplied)",
            "FactoryDB result": (ref or {}).get("factory_data_value", ""), "MFGAI result": c.get("mfgai_value"),
            "Difference": diff, "Explanation": (ref or {}).get("explanation", ""), "Final disposition": disp,
            "MFGAI warnings": c.get("warnings", "")})
    summary: Dict[str, Dict[str, int]] = {cat: {} for cat in CATEGORIES}
    for r in out:
        s = summary.setdefault(r["Category"], {})
        key = r["Final disposition"].split(" (")[0]
        s[key] = s.get(key, 0) + 1
    problems = []
    for cat in CATEGORIES:
        s = summary.get(cat, {})
        if not s.get("MATCH"):
            problems.append(f"{cat}: no MATCH recorded")
        for bad in ("DIFFERENCE-UNEXPLAINED", "KNOWN DIFFERENCE - NEEDS APPROVAL"):
            if s.get(bad):
                problems.append(f"{cat}: {s[bad]} row(s) {bad}")
    return {"rows": out, "summary": summary, "problems": problems,
            "verdict": "PARITY ESTABLISHED" if not problems else "PARITY NOT ESTABLISHED"}


def to_markdown(res: Dict[str, Any]) -> str:
    lines = [f"# FactoryDB parity report - {res['verdict']}", ""]
    for p in res["problems"]:
        lines.append(f"* {p}")
    lines += ["", "| Category | Dispositions |", "|---|---|"]
    for cat, s in res["summary"].items():
        lines.append(f"| {cat} | {', '.join(f'{k}: {v}' for k, v in sorted(s.items())) or 'no rows'} |")
    cols = ["Machine ID", "Date/time range", "Category", "Metric", "Relevant configuration", "Inputs / query conditions",
            "FactoryDB result", "MFGAI result", "Difference", "Explanation", "Final disposition"]
    lines += ["", "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in res["rows"]:
        lines.append("| " + " | ".join(str(r[c]).replace("|", "/") for c in cols) + " |")
    return "\n".join(lines)


def _read(path: str) -> List[Dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mfgai_csv")
    ap.add_argument("reference_csv")
    ap.add_argument("--context")
    ap.add_argument("--out", default="parity_report.md")
    a = ap.parse_args(argv)
    ctx = json.load(open(a.context, encoding="utf-8")) if a.context else None
    res = compare(_read(a.mfgai_csv), _read(a.reference_csv), ctx)
    md = to_markdown(res)
    open(a.out, "w", encoding="utf-8").write(md)
    print(md.split("\n\n")[0])
    print(f"Report written to {a.out}")
    return 0 if res["verdict"] == "PARITY ESTABLISHED" else 1


if __name__ == "__main__":
    sys.exit(main())
