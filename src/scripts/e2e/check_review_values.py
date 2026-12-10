"""Check the chatbot's values against the FactoryDB report screens verified in the review (Nov 2026).

    python -m scripts.e2e.check_review_values          (from src/, with .env pointing at the FactoryDB database)

Read-only. Each line is one value from the comparison doc: the FactoryDB screen value and what the chatbot's
calculation gives now. Exit code 1 when any value differs, so it can run after every change. The automatic test
suite never connects to FactoryDB; this script is the value check against the real data."""
from __future__ import annotations

import sys
from unittest.mock import patch

from dotenv import load_dotenv

load_dotenv(".env")

from analytics import analytics_engine as eng                          # noqa: E402
from backend.manufacturing_source import get_service                  # noqa: E402

TOL = 0.005          # values are compared at FactoryDB's 2-decimal display


def _ids():
    names = {"NOVA-02": None, "HMC -2": None, "VC-9": None}
    for m in get_service().repo.list_machines():
        for n in names:
            if (m.machine_name or "").strip().upper().startswith(n.upper()):
                names[n] = m.machine_id
    missing = [n for n, v in names.items() if not v]
    if missing:
        sys.exit(f"Machines not found in FactoryDB: {', '.join(missing)}")
    return names


def _shift_values(result, key):
    data = result.get("data") or {}
    return [s.get(key) for s in data.get("shifts") or []], (data.get("average_over_occurrences") or {}).get(key)


def checks(ids):
    nova, hmc, vc9 = ids["NOVA-02"], ids["HMC -2"], ids["VC-9"]
    out = []

    def add(question, label, expected, got):
        out.append((question, label, expected, got))

    q = "OEE of NOVA-02 on 23 June 2026"
    d = eng.calculate_oee(nova, "2026-06-23", "2026-06-23")["data"]
    add(q, "OEE %", 73.27, d.get("oee"))
    add(q, "Utilization %", 69.52, d.get("utilization"))
    add(q, "Parts", 79, d.get("production_count"))

    q = "OEE of NOVA-02 from 22 June 2026 to 23 June 2026 (Average OEE)"
    d = eng.calculate_oee(nova, "2026-06-22", "2026-06-23")["data"]
    add(q, "Average OEE %", 36.63, d.get("oee"))
    add(q, "Parts", 111, d.get("production_count"))

    q = "OEE of NOVA-02 on 13 May 2026 (OEE report Total Output)"
    d = eng.calculate_oee(nova, "2026-05-13", "2026-05-13")["data"]
    add(q, "OEE %", 97.77, d.get("oee"))
    add(q, "Total Output", 383, d.get("production_count"))

    for day, total, shifts in (("2026-05-13", 384, [171, 136, 77]), ("2026-06-23", 79, [20, 32, 27])):
        q = f"Production of NOVA-02 on {day} (Part Count Query)"
        d = eng.get_machine_production_summary(nova, day, day, user_id=1)["data"]
        add(q, "Parts", total, d.get("total_production"))
        add(q, "Parts per shift A/B/C", shifts, [s.get("production") for s in d.get("daily_data") or []])

    q = "Shift wise OEE of NOVA-02 on 23 June 2026"
    vals, avg = _shift_values(eng.get_shift_analytics(nova, "2026-06-23", "2026-06-23", "oee"), "oee")
    add(q, "OEE % per shift", [40.72, 87.97, 90.13], vals)
    add(q, "Average OEE %", 72.94, avg)

    q = "Shift wise utilization of NOVA-02 on 23 June 2026"
    vals, avg = _shift_values(eng.get_shift_analytics(nova, "2026-06-23", "2026-06-23", "utilization"), "utilization")
    add(q, "Utilization % per shift", [42.43, 80.30, 85.30], vals)
    add(q, "Average Utilization %", 69.34, avg)

    q = "Operator wise OEE of NOVA-02 on 23 June 2026"
    d = eng.get_operator_wise_oee(nova, "2026-06-23", "2026-06-23", "day")["data"]
    add(q, "Average OEE %", 66.51, d.get("average_oee"))

    q = "OEE of HMC -2 on 13 May 2026"
    d = eng.calculate_oee(hmc, "2026-05-13", "2026-05-13")["data"]
    add(q, "OEE %", 38.46, d.get("oee"))
    add(q, "Total Output", 9, d.get("production_count"))

    q = "OEE of HMC -2 for each shift on 13 May 2026"
    vals, avg = _shift_values(eng.get_shift_analytics(hmc, "2026-05-13", "2026-05-13", "oee"), "oee")
    add(q, "OEE % per shift", [70.96, 37.70, 0.0], vals)
    add(q, "Average OEE %", 36.22, avg)

    q = "Downtime of HMC -2 on 23 June 2026 (03:00:05)"
    d = eng.get_machine_downtime(hmc, "2026-06-23", "2026-06-23")["data"]
    add(q, "Downtime minutes", round(10805 / 60, 2), round(d.get("total_downtime_minutes") or 0, 2))

    q = "Setup time of HMC -2 on 13 May 2026"
    from backend.function_registry import get_machine_setup_time
    d = get_machine_setup_time("2026-05-13", "2026-05-13", machine_id=hmc, user_id=1)["data"]
    add(q, "Setup seconds", 0, d.get("actual_setup_seconds"))

    q = "Utilization of HMC -2 in May 2026 (Monthly Utilization)"
    d = eng.calculate_oee(hmc, "2026-05-01", "2026-05-31")["data"]
    add(q, "Utilization %", 28.57, d.get("utilization"))
    add(q, "Effective utilization %", 15.47, d.get("effective_utilization"))
    add(q, "Capacity utilization %", 58.38, d.get("capacity_utilization"))
    add(q, "Total Output", 256, (d.get("utilization_basis") or {}).get("output"))

    q = "Part wise OEE of HMC -2 on 19 June 2026"
    d = eng.get_part_wise_oee(hmc, "2026-06-19", "2026-06-19", "day")["data"]
    day = (d.get("days") or [{}])[0]
    add(q, "Total OEE %", 47.63, day.get("total_oee"))
    add(q, "OEE % per shift", [95.16, 47.74, 0.0], list((day.get("shift_oee") or {}).values()))

    q = "Shift-wise OEE by product for HMC -2 on 19 June 2026"
    d = eng.get_part_wise_oee(hmc, "2026-06-19", "2026-06-19", "shift")["data"]
    add(q, "Average OEE %", 47.63, d.get("average_oee"))

    q = "Production of HMC -2 for product 100001 on 13 May 2026 (Work Order, Actual Qty)"
    d = eng.get_work_order_production(hmc, "2026-05-13", "2026-05-13", product_id="100001")["data"]
    add(q, "Actual Qty", 9, sum(int(r.get("actual_qty") or 0) for r in d.get("rows") or []))

    for day in ("2026-05-13", "2026-06-23"):
        q = f"VC-9 OEE on {day} (no signal all day; FactoryDB OEE report)"
        d = eng.calculate_oee(vc9, day, day)["data"]
        add(q, "OEE %", 0.0, d.get("oee"))
        add(q, "Availability % / Performance % / Quality %", [0.0, 0.0, 100.0],
            [d.get("availability"), d.get("performance"), d.get("quality")])
        add(q, "No signal", True, d.get("no_signal"))
    return out


def same(expected, got):
    if isinstance(expected, list):
        return isinstance(got, list) and len(got) == len(expected) and all(same(e, g) for e, g in zip(expected, got))
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return abs(float(got) - float(expected)) <= TOL
        except (TypeError, ValueError):
            return False
    return expected == got


def main():
    ids = _ids()
    with patch("backend.authorization.get_authorized_machine_ids", return_value=set(ids.values())):
        rows = checks(ids)
    failed = 0
    for question, label, expected, got in rows:
        ok = same(expected, got)
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {question} | {label}: FactoryDB {expected} | chatbot {got}")
    print(f"\n{len(rows) - failed} of {len(rows)} values match FactoryDB.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
