"""Compare COSMOS backend results with independent raw-table reference SQL (scripts/e2e/reference_sql.sql rules).

Read-only. The reference queries do not use COSMOS code or DigiFAC's daily-view SELECT, so they check the
implementation from outside. Expected differences are explained, not hidden:
  * status/downtime seconds: identical unless a sample is stamped exactly at midnight inside the window
    (DigiFAC's daily views include it in both days, U-02);
  * production / alarm records: the daily view merges fully identical samples in a 15-minute bucket, so counts
    can differ by the number of merged rows.

    python scripts/e2e/compare_reference.py MACHINE_ID START_DATE END_DATE [--json out.json]
"""
import argparse, json, os, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("machine"); ap.add_argument("start"); ap.add_argument("end"); ap.add_argument("--json")
    a = ap.parse_args()
    from backend.manufacturing_source import get_service
    from analytics.analytics_engine import _period
    svc = get_service()
    w = _period(svc, a.start, a.end)
    m = svc.repo.get_machine(a.machine)
    freq = int(svc.repo.settings.frequency_seconds)
    maxdiff = int(svc.repo.settings.max_diff_part_count)
    lo, hi = w.start.replace(microsecond=0), w.end.replace(microsecond=0)
    q = svc.repo._q
    out = {"machine": a.machine, "window": [str(lo), str(hi)], "checks": []}

    def check(name, cosmos, reference, note=""):
        same = cosmos == reference
        out["checks"].append({"check": name, "cosmos": cosmos, "reference": reference, "identical": same,
                              "difference": None if same else _diff(cosmos, reference), "note": note})
        print(f"{'OK  ' if same else 'DIFF'} {name:26s} cosmos={str(cosmos)[:90]}  ref={str(reference)[:90]}"
              + (f"  ({note})" if note and not same else ""), flush=True)

    t = time.perf_counter()
    ref_status = {str(s): int(n) * freq for s, n in q(
        "SELECT status, count(*) FROM machinerealtimehistory WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s "
        "AND status IS NOT NULL GROUP BY status", (a.machine, lo, hi))}
    ref_codes = {str(c): int(n) * freq for c, n in q(
        "SELECT commondowntime, count(commondowntime) FROM machinerealtimehistory WHERE machineid=%s "
        "AND timestamp1 BETWEEN %s AND %s AND status='12' GROUP BY commondowntime", (a.machine, lo, hi))}
    ref_parts = q(
        "WITH raw AS (SELECT date_trunc('day', timestamp1) AS vday, timestamp1, "
        "NULLIF(NULLIF(NULLIF(currentpartcounttotal,'B'),'NA'),'')::numeric AS c FROM machinerealtimehistory "
        "WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s), "
        "f AS (SELECT vday, timestamp1, max(c) OVER (PARTITION BY vday ORDER BY timestamp1 "
        "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS c FROM raw), "
        "d AS (SELECT lead(c) OVER (PARTITION BY vday ORDER BY timestamp1) - c AS d FROM f) "
        "SELECT coalesce(sum(d) FILTER (WHERE d >= 0 AND d < %s), 0) FROM d", (a.machine, lo, hi, maxdiff))[0][0]
    ref_rej = q("SELECT sum(rejectedcount) FROM rejectioncountdb WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s",
                (a.machine, lo, hi))[0][0]
    ref_alarm = {str(c): int(n) for c, n in q(
        "SELECT alarmcode, count(*) FROM machinerealtimehistory WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s "
        "AND status='13' AND alarmcode NOT IN ('NA','-1') GROUP BY alarmcode", (a.machine, lo, hi))}
    out["reference_seconds"] = round(time.perf_counter() - t, 1)

    t = time.perf_counter()
    dt = svc.downtime([a.machine], w)
    oee = svc.oee([a.machine], w)
    al = svc.alarm_history([a.machine], w)
    rj = svc.rejections([a.machine], w)
    prod = svc.production([a.machine], w, by_program=False)
    statuses = svc.repo.status_seconds_by_status(m, w) if svc.repo.covers(m, w) else \
        svc.repo.direct_history_downtime(m, w)["status_seconds_by_status"]
    out["cosmos_seconds"] = round(time.perf_counter() - t, 1)

    check("status_seconds", dict(sorted(statuses.items())), dict(sorted(ref_status.items())), "midnight sample in two views")
    if dt.data:
        check("idle_seconds_status12", dt.data["idle_seconds"], ref_status.get("12", 0))
        check("alarm_seconds_status13", dt.data["alarm_seconds"], ref_status.get("13", 0))
    by_code = svc.repo.downtime_seconds_by_code(m, w) if svc.repo.covers(m, w) else \
        svc.repo.direct_history_downtime(m, w)["downtime_seconds_by_code"]
    check("downtime_by_code_seconds", dict(sorted(by_code.items())), dict(sorted(ref_codes.items())))
    if oee.data and oee.data.get("inputs_seconds"):
        ins = oee.data["inputs_seconds"]
        check("oee_power_time_PT", int(ins["PT"]), sum(v for k, v in ref_status.items() if k != "B"),
              "PT = samples with status != 'B' x frequency")
        check("oee_operation_time_OT", int(ins["OT"]), ref_status.get("11", 0), "OT = status '11' samples")
    prod_parts = (prod.data or {}).get("part_count")
    check("production_parts", None if prod_parts is None else float(prod_parts), float(ref_parts),
          "daily view merges identical samples / counter forward-fill at day start")
    check("rejected_quantity", (rj.data or {}).get("total_rejected"), None if ref_rej is None else int(ref_rej))
    if al.data:
        cosmos_alarm = {str(c["alarm_code"]): int(c["count"]) for c in al.data.get("by_code") or []}
        ignored = al.data.get("ignored_episode_count") or 0
        check("alarm_records_total", sum(cosmos_alarm.values()) + ignored, sum(ref_alarm.values()),
              "daily view merges identical samples")
    out["states"] = {"downtime": dt.status.value, "oee": oee.status.value, "alarms": al.status.value,
                     "rejection": rj.status.value, "production": prod.status.value}
    print(f"reference {out['reference_seconds']} s, cosmos {out['cosmos_seconds']} s, states {out['states']}")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")


def _diff(a, b):
    try:
        if isinstance(a, dict) and isinstance(b, dict):
            return {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)}
        return float(a) - float(b)
    except Exception:
        return f"{a} vs {b}"


if __name__ == "__main__":
    main()
