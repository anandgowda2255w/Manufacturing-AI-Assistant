"""Run COSMOS for a list of parity scenarios and write its results to CSV (no DigiFAC reference involved).

    python -m scripts.parity.parity_runner scenarios.json --out cosmos_results.csv

scenarios.json: [{"id": "S1", "machine_id": "<DigiFAC machine id>", "start": "2026-04-01T06:00:00",
                  "end": "2026-04-02T06:00:00", "categories": ["production","oee","downtime","alarms","setup"]}]
or  {"date": "2026-04-01"} instead of start/end (a DigiFAC production day: starts at the first enabled shift).
Writes cosmos_results.csv and cosmos_context.json (settings + machine configuration used).
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime
from typing import Any, Dict, Iterable, List

CATEGORIES = ("production", "oee", "downtime", "alarms", "setup")
FIELDS = ["scenario_id", "machine_id", "start", "end", "category", "metric", "cosmos_value", "cosmos_status",
          "reason_code", "warnings"]


def _rows_for(category: str, res) -> List[Dict[str, Any]]:
    d = res.data or {}
    m: Dict[str, Any] = {}
    if category == "production":
        m = {"part_count": d.get("part_count")}
    elif category == "oee":
        for k in ("availability_pct", "performance_pct", "quality_pct", "oee_pct", "utilisation_pct",
                  "effective_utilisation_pct", "capacity_utilisation_pct"):
            m[k] = d.get(k)
    elif category == "downtime":
        for k in ("total_downtime_seconds", "idle_seconds", "alarm_seconds"):
            m[k] = d.get(k)
        for r in d.get("reasons", []):
            m[f"reason_{r['code']}_seconds"] = r["seconds"]
    elif category == "alarms":
        m = {"alarm_count": d.get("alarm_count"), "alarm_total_seconds": sum(e["duration_seconds"] for e in d.get("episodes", [])) if d else None,
             "alarm_status_source": d.get("status_source")}
    elif category == "setup":
        cnt = d.get("setup_event_count")
        st = (d.get("setup_event_count_status") or {}).get("status")
        m = {"actual_setup_seconds": d.get("actual_setup_seconds"),
             "setup_event_count": cnt if st != "UNSUPPORTED" else "UNSUPPORTED"}
    if not m:
        m = {"(no data)": None}
    return [{"category": category, "metric": k, "cosmos_value": v} for k, v in m.items()]


def run(service, scenarios: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from digifac.window import TimeWindow
    out: List[Dict[str, Any]] = []
    for sc in scenarios:
        if "date" in sc:
            pd = service.production_day(date.fromisoformat(sc["date"]))
            if pd.data is None:
                window = None
            else:
                window = TimeWindow(pd.data["start"], pd.data["end"])
        else:
            window = TimeWindow(datetime.fromisoformat(sc["start"]), datetime.fromisoformat(sc["end"]))
        for cat in sc.get("categories", CATEGORIES):
            base = {"scenario_id": sc["id"], "machine_id": sc["machine_id"],
                    "start": window.start.isoformat() if window else "", "end": window.end.isoformat() if window else ""}
            if window is None:
                out.append({**base, "category": cat, "metric": "(period)", "cosmos_value": None,
                            "cosmos_status": "UNAVAILABLE", "reason_code": "NO_SHIFT_CONFIGURATION", "warnings": ""})
                continue
            mid = sc["machine_id"]
            res = {"production": lambda: service.production([mid], window, by_program=False),
                   "oee": lambda: service.oee([mid], window),
                   "downtime": lambda: service.downtime([mid], window),
                   "alarms": lambda: service.alarm_history([mid], window, include_ignored=True),
                   "setup": lambda: service.setup_time([mid], window)}[cat]()
            for row in _rows_for(cat, res):
                out.append({**base, **row, "cosmos_status": res.status.value, "reason_code": res.reason_code or "",
                            "warnings": " | ".join(res.warnings)})
    return out


def write_csv(rows: List[Dict[str, Any]], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, FIELDS)
        w.writeheader()
        w.writerows(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios")
    ap.add_argument("--out", default="cosmos_results.csv")
    a = ap.parse_args(argv)
    sys.path.insert(0, ".")
    from digifac.errors import DigiFacDataSourceError
    from digifac.factory import build_service_from_env
    try:
        svc = build_service_from_env()
    except DigiFacDataSourceError as exc:
        print(f"Cannot connect ({exc.category}): {exc.message}")
        return 2
    with open(a.scenarios, encoding="utf-8") as fh:
        scenarios = json.load(fh)
    rows = run(svc, scenarios)
    write_csv(rows, a.out)
    ctx = {"settings": svc.repo.settings.as_audit_dict(), "plant_timezone": svc.repo.plant_timezone,
           "machines": {sc["machine_id"]: (lambda m: m and m.__dict__)(svc.repo.get_machine(sc["machine_id"])) for sc in scenarios}}
    with open("cosmos_context.json", "w", encoding="utf-8") as fh:
        json.dump(ctx, fh, indent=2, default=str)
    print(f"{len(rows)} result rows written to {a.out}; context in cosmos_context.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
