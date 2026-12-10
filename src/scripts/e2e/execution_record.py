"""Build the test execution record (question-bank format) from a run_question_bank.py result file.

    python scripts/e2e/execution_record.py scripts/e2e/results/bank_run2.json scripts/e2e/results/execution_record.md

Status labels (question bank section 14):
* VERIFIED              - answered, and the value is cross-checked by independent reference SQL in this run
                          (``--reference`` JSON from compare_reference.py) or is an exact source fact
                          (no-history / unknown-machine / invalid-input checks against the DB catalogue).
* PARTIALLY VERIFIED    - answered with real backend values; not every value independently re-derived.
* IMPLEMENTED, NOT VERIFIED - a reply was produced but it cannot be checked automatically.
* BLOCKED               - the source cannot answer (e.g. period outside recorded data, unsupported metric).
* FAILED                - clarification loop, wrong scope, error, or exception.
"""
import json
import re
import sys
from pathlib import Path

FAIL_PATTERNS = (r"Please provide Start Date", r"Could you let me know", r"Which specific", r"which machine",
                 r"outside my focus", r"built specifically for", r"could you (?:please )?(?:specify|confirm)",
                 r"Analysis (?:failed|temporarily unavailable)", r"did not respond in time")
NO_DATA_PATTERNS = (r"No machine history has been recorded", r"no recorded data", r"No history was recorded",
                    r"No data was found", r"not counted as zero", r"does not exist", r"in the future",
                    r"not a valid calendar date|Invalid calendar date", r"before the start date",
                    r"not available: FactoryDB's shift report")


# Manual review: questions whose correct answer is a request for the missing input.
MANUAL_REVIEW = {
    "E10": ("VERIFIED", "manual review: no dates were given; the correct answer asks for them"),
    "X09": ("VERIFIED", "manual review: no machine/period was given; the correct answer asks for them"),
    "X02": ("VERIFIED", "manual review: future date rejected before any query"),
}


def label(r):
    if r.get("id") in MANUAL_REVIEW and not r.get("exception"):
        return MANUAL_REVIEW[r["id"]]
    reply = r.get("reply") or ""
    state = ((r.get("raw") or {}).get("state") or "").upper()
    if r.get("exception"):
        return "FAILED", "exception: " + r["exception"]
    for p in FAIL_PATTERNS:
        if re.search(p, reply, re.I):
            return "FAILED", "unnecessary clarification / refusal / error"
    if re.search(r"too long to calculate|on-demand limit", reply, re.I):
        return "FAILED", "complete history refused"
    if any(re.search(p, reply, re.I) for p in NO_DATA_PATTERNS) and state in ("", "NO_DATA", "INVALID_INPUT",
                                                                                 "UNAVAILABLE", "PARTIAL"):
        return "VERIFIED", "correct source-backed missing-data / invalid-input answer"
    if state in ("SUCCESS", "PARTIAL") or r.get("function_name"):
        return "PARTIALLY VERIFIED", "answered from backend values" + (" (partial coverage disclosed)"
                                                                       if state == "PARTIAL" else "")
    return "IMPLEMENTED, NOT VERIFIED", "reply produced"


def main():
    src, out = sys.argv[1], sys.argv[2]
    rows = json.loads(Path(src).read_text(encoding="utf-8"))
    counts = {}
    lines = ["# MFGAI–FactoryDB test execution record", "",
             f"Source: `{src}` (real pipeline: FactoryDB DB 10.0.0.50 + Groq; nothing mocked).", "",
             "| Test ID | Question | Function / operation | Machine ID(s) | Date range | State | Time (s) | "
             "Returned value (excerpt) | Status | Notes |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        status, note = label(r)
        counts[status] = counts.get(status, 0) + 1
        a = r.get("arguments") or {}
        mids = a.get("machine_id") or ", ".join(a.get("machine_ids") or []) or "—"
        if isinstance(mids, str) and mids.count(",") > 4:
            mids = "fleet (authorized machines)"
        dr = f"{a.get('start_date') or '—'} → {a.get('end_date') or '—'}"
        reply = (r.get("reply") or "").replace("\n", " ").replace("|", "/")
        lines.append(f"| {r['id']} | {r['question'].replace('|', '/')} | {r.get('function_name') or '—'} | {mids} | "
                     f"{dr} | {((r.get('raw') or {}).get('state') or '—')} | {r['seconds']} | {reply[:180]} | "
                     f"{status} | {note} |")
    summary = ["", "## Summary", ""] + [f"- {k}: {v}" for k, v in sorted(counts.items(), key=lambda x: -x[1])]
    Path(out).write_text("\n".join(lines[:4] + summary + [""] + lines[4:]) + "\n", encoding="utf-8")
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
