"""Read-only probe of the FactoryDB PostgreSQL database (run on the machine that can reach it).

    python -m scripts.parity.db_probe [--out probe_report.json]

Needs only ``MFGAI_FACTORY_DSN`` (SELECT privileges). It never writes, never prints credentials, and returns aggregate
information only (no raw production rows). Share the JSON/markdown output to verify the parity assumptions: real column names and types, deployed settings, shift configuration, history types, how fully
``orgstatus`` is populated, daily-view coverage and which machines FactoryDB reports hide.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Dict, List
import logging

_log = logging.getLogger(__name__)

KEY_TABLES = ("devicesettings", "machinerealtime", "machinerealtimehistory", "machinerawdata", "shiftsettings",
              "shiftmanager", "downtimesettings", "alarmsettings", "rejectioncountdb", "rejection", "productioninfile",
              "productionoutfile", "workcentre", "mqttserversettings", "devicerawdatasettings", "othersettings",
              "scriptsettings", "groupsettings", "categorysettings", "inchargesettings", "machinebrandsettings")


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as exc:                                    # sanitised category only
        from factory_data.errors import classify
        return {"error": classify(exc).category} if default is None else default


def probe(repo) -> Dict[str, Any]:
    q = repo._q
    out: Dict[str, Any] = {"probe_version": 1}
    out["server_version"] = _safe(lambda: q("SHOW server_version")[0][0])
    out["extensions"] = _safe(lambda: [r[0] for r in q("SELECT extname FROM pg_extension ORDER BY 1")])

    tables: Dict[str, Any] = {}
    for t in KEY_TABLES:
        cols = _safe(lambda t=t: q("SELECT column_name, data_type FROM information_schema.columns "
                                   "WHERE table_name = %s AND table_schema = current_schema() ORDER BY ordinal_position",
                                   (t,)))
        tables[t] = ({"present": bool(cols), "columns": {c: d for c, d in cols}} if isinstance(cols, list)
                     else {"present": None, **cols})
    out["tables"] = tables

    s = repo.settings
    out["settings"] = s.as_audit_dict()
    out["settings_note"] = "validated values currently read by MFGAI (see factory_data/settings.py for the rules)"

    dev_cols = set(tables["devicesettings"].get("columns", {}))
    want = [c for c in ("machineid", "machinename", "enable1", "historytype", "timecalculationtype", "ignorealarms",
                        "groupid", "brandid", "categoryid", "inchargeid", "pwrmax", "oprmax", "cutmax", "dtclasscalc")
            if c in dev_cols]
    if want:
        rows = _safe(lambda: q(f"SELECT {', '.join(want)} FROM devicesettings ORDER BY machineid LIMIT 1000"))
        out["machines"] = [dict(zip(want, r)) for r in rows] if isinstance(rows, list) else rows
    out["reportable_machines"] = _safe(lambda: [m.machine_id for m in repo.list_machines()])
    out["enabled_machines_hidden_from_reports"] = _safe(lambda: repo.excluded_enabled_machines())
    if "historytype" in dev_cols:
        out["history_type_distribution"] = _safe(lambda: dict(q("SELECT historytype, count(*) FROM devicesettings GROUP BY 1")))
    if "timecalculationtype" in dev_cols:
        out["time_calculation_type_distribution"] = _safe(
            lambda: dict(q("SELECT timecalculationtype, count(*) FROM devicesettings GROUP BY 1")))

    sh = tables["shiftsettings"].get("columns", {})
    if sh:
        cols = [c for c in ("slno", "shiftname", "starttime", "endtime", "totalhours", "enable1", "shiftid") if c in sh]
        rows = _safe(lambda: q(f"SELECT {', '.join(cols)} FROM shiftsettings ORDER BY slno"))
        if isinstance(rows, list):
            shifts: List[Dict[str, Any]] = []
            for r in rows:
                d = {c: (v.isoformat() if hasattr(v, "isoformat") else v) for c, v in zip(cols, r)}
                try:   # U-04 evidence: clock length vs configured total hours
                    st, en = r[cols.index("starttime")], r[cols.index("endtime")]
                    clock = ((en.hour * 60 + en.minute) - (st.hour * 60 + st.minute)) % (24 * 60) / 60.0
                    d["clock_hours"] = clock
                    if "totalhours" in cols and r[cols.index("totalhours")] is not None:
                        d["totalhours_matches_clock"] = abs(float(r[cols.index("totalhours")]) - clock) < 0.01
                except Exception:
                    _log.debug("Shift clock-length check failed for one shift row", exc_info=True)
                shifts.append(d)
            out["shifts"] = shifts
            if "shiftid" in cols:
                out["shift_groups"] = _safe(lambda: dict(q("SELECT shiftid, count(*) FROM shiftsettings GROUP BY 1")))
        else:
            out["shifts"] = rows

    hist = tables["machinerealtimehistory"].get("columns", {})
    if hist:
        out["history_coverage"] = _safe(lambda: [
            {"machineid": r[0], "rows": r[1], "first": r[2].isoformat() if r[2] else None,
             "last": r[3].isoformat() if r[3] else None}
            for r in q("SELECT machineid, count(*), min(timestamp1), max(timestamp1) FROM machinerealtimehistory "
                       "GROUP BY machineid ORDER BY machineid LIMIT 1000")])
        if "orgstatus" in hist:
            tot = q("SELECT count(*), count(*) FILTER (WHERE orgstatus IS NOT NULL AND orgstatus <> '') "
                    "FROM machinerealtimehistory")[0]
            out["orgstatus"] = {
                "rows": tot[0], "populated": tot[1],
                "populated_ratio": (tot[1] / tot[0]) if tot[0] else None,
                "status_vs_orgstatus": _safe(lambda: [
                    {"status": r[0], "orgstatus": r[1], "rows": r[2]} for r in q(
                        "SELECT status, orgstatus, count(*) FROM machinerealtimehistory GROUP BY 1, 2 "
                        "ORDER BY 3 DESC LIMIT 40")]),
                "rows_where_status_differs_from_orgstatus": q(
                    "SELECT count(*) FROM machinerealtimehistory WHERE orgstatus IS NOT NULL AND orgstatus <> '' "
                    "AND orgstatus <> status")[0][0]}
        else:
            out["orgstatus"] = {"present": False}
        out["alarm_codes_top"] = _safe(lambda: [
            {"alarmcode": r[0], "rows": r[1]} for r in q(
                "SELECT alarmcode, count(*) FROM machinerealtimehistory WHERE status = '13' GROUP BY 1 "
                "ORDER BY 2 DESC LIMIT 15")])

    views = _safe(lambda: [r[0] for r in q("SELECT matviewname FROM pg_matviews WHERE matviewname ~ '_[0-9]{8}$'")])
    if isinstance(views, list):
        days = sorted({re.search(r"(\d{8})$", v).group(1) for v in views})
        out["daily_views"] = {"count": len(views), "first_day": days[0] if days else None,
                              "last_day": days[-1] if days else None, "distinct_days": len(days)}
    else:
        out["daily_views"] = views
    out["downtime_settings"] = _safe(lambda: [
        {"code": r[0], "name": r[1], "type": r[2], "enabled": r[3]} for r in q(
            "SELECT downtimecode, downtimename, downtimetype, enable1 FROM downtimesettings ORDER BY 1")])
    asc = tables["alarmsettings"].get("columns", {})
    if asc:
        out["alarm_settings_summary"] = _safe(lambda: {"rows": q("SELECT count(*) FROM alarmsettings")[0][0],
                                                       "ignored_codes": q("SELECT count(*) FROM alarmsettings WHERE ignorealarm")[0][0]})
    return out


def to_markdown(r: Dict[str, Any]) -> str:
    lines = ["# FactoryDB database probe", f"* PostgreSQL {r.get('server_version')}; extensions: {r.get('extensions')}"]
    missing = [t for t, v in r["tables"].items() if v.get("present") is False]
    lines.append(f"* Missing tables: {missing or 'none'}")
    lines.append(f"* Settings read by MFGAI: {r['settings']}")
    lines.append(f"* Reportable machines: {len(r.get('reportable_machines') or [])}; enabled but hidden from reports: "
                 f"{r.get('enabled_machines_hidden_from_reports')}")
    lines.append(f"* History types: {r.get('history_type_distribution')}; time calculation types: "
                 f"{r.get('time_calculation_type_distribution')}")
    lines.append(f"* Shifts: {r.get('shifts')}; shift groups: {r.get('shift_groups')}")
    lines.append(f"* orgstatus: {r.get('orgstatus')}")
    lines.append(f"* Daily views: {r.get('daily_views')}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="probe_report.json")
    a = ap.parse_args(argv)
    sys.path.insert(0, ".")
    from factory_data.errors import FactoryDataSourceError
    from factory_data.factory import build_repository_from_env
    try:
        repo = build_repository_from_env()
    except FactoryDataSourceError as exc:
        print(f"Cannot connect ({exc.category}): {exc.message}\nRun `python -m factory_data.diagnose` for hints.")
        return 2
    report = probe(repo)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, default=str)
    print(to_markdown(report))
    print(f"\nFull report written to {a.out} (aggregates only; no credentials).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
