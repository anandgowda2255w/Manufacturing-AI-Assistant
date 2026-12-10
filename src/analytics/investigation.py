"""Evidence-based performance investigation for one machine and period.

Answers "why is OEE low?", "what is causing production losses?", "show complete manufacturing
performance" with figures the backend has verified; nothing here is computed by an LLM.

* Every section comes from the existing FactoryDB-rule services (OEE, downtime, setup, alarms,
  rejection) on the SAME window. With ``RequestBundledRepository`` they share one evaluation of
  FactoryDB's daily view, so the investigation costs about as much as a single OEE request.
* The time breakdown uses FactoryDB's status codes: 11 running, 12 idle/downtime, 13 alarm, B offline
  (status 'B' is excluded from power time by FactoryDB). Time without any sample is reported as
  unrecorded, never as downtime or zero.
* Findings are recorded facts, ordered by size. ``possible_factors`` only name what a status or a
  reason code means; no root cause is asserted.
* A section that cannot be computed (e.g. a period too long for on-demand evaluation, no counters)
  is listed with its reason, and the overall status becomes PARTIAL.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from factory_data.results import Status
import logging

_log = logging.getLogger(__name__)

STATUS_LABELS = {"11": "Running", "12": "Idle / downtime", "13": "Alarm", "B": "Offline (no power / no signal)"}


def _hours(seconds) -> Optional[float]:
    return None if seconds is None else round(float(seconds) / 3600.0, 2)


def _share(part, whole) -> Optional[float]:
    return None if not whole or part is None else round(100.0 * float(part) / float(whole), 1)


def _section(res) -> Dict[str, Any]:
    ok = res.status == Status.SUCCESS
    return {"state": res.status.value, "reason_code": res.reason_code,
            "message": None if ok else (res.message or res.status.value)}


def investigate(svc, machine_id: str, window, start_date, end_date) -> Dict[str, Any]:
    from analytics.analytics_engine import _err
    m = svc.repo.get_machine(machine_id)
    if m is None:
        return _err(f"Machine '{machine_id}' is not configured in FactoryDB.", state="INVALID_INPUT",
                    reason_code="UNKNOWN_MACHINE")
    period_s = int(window.seconds)
    sections: Dict[str, Dict[str, Any]] = {}
    data: Dict[str, Any] = {"machine_id": machine_id, "machine_name": m.machine_name,
                            "start_date": str(start_date), "end_date": str(end_date),
                            "period_seconds": period_s}

    # -- time breakdown by FactoryDB status ---------------------------------------------------------
    statuses = None
    try:
        if getattr(svc.repo, "covers", None) and svc.repo.covers(m, window):
            statuses = svc.repo.status_seconds_by_status(m, window)
        elif m.history_type == 1:
            statuses = svc.repo.direct_history_downtime(m, window)["status_seconds_by_status"]
        sections["time_breakdown"] = {"state": "SUCCESS" if statuses else "NO_DATA", "reason_code": None,
                                      "message": None if statuses else "No samples were recorded in this period."}
    except Exception as exc:                                     # sanitized by the repository
        sections["time_breakdown"] = {"state": "UNAVAILABLE", "reason_code": type(exc).__name__,
                                      "message": str(getattr(exc, "public_message", "")) or "Status time unavailable."}
    if statuses:
        recorded = sum(statuses.values())
        rows = [{"state": STATUS_LABELS.get(str(k), f"Status {k}"), "status_code": str(k),
                 "seconds": int(v), "hours": _hours(v), "share_of_period_pct": _share(v, period_s)}
                for k, v in sorted(statuses.items(), key=lambda kv: -kv[1])]
        unrecorded = max(0, period_s - recorded)
        if unrecorded:
            rows.append({"state": "Unrecorded (no samples; not counted as downtime)", "status_code": None,
                         "seconds": unrecorded, "hours": _hours(unrecorded),
                         "share_of_period_pct": _share(unrecorded, period_s)})
        data["time_breakdown"] = rows
        data["recorded_seconds"] = recorded
        if recorded > period_s:
            data["sampling_note"] = (f"Recorded time {_hours(recorded)} h exceeds the {_hours(period_s)} h period. "
                                     "Recorded samples x the configured sample frequency exceed the period length: samples arrived more often than configured. FactoryDB time values (samples x frequency) are therefore overstated for this period.")

    # -- OEE components -----------------------------------------------------------------------------
    oee_res = svc.oee([machine_id], window)
    sections["oee"] = _section(oee_res)
    if oee_res.status == Status.SUCCESS and oee_res.data:
        d = oee_res.data
        inputs = d.get("inputs_seconds") or {}
        data["oee"] = {"oee_pct": d.get("oee_pct"), "availability_pct": d.get("availability_pct"),
                       "performance_pct": d.get("performance_pct"), "quality_pct": d.get("quality_pct"),
                       "part_count": d.get("part_count_total"), "rejected_count": d.get("rejected_count"),
                       "standard_operating_time_hours": _hours(inputs.get("SOP")),
                       "operation_time_hours": _hours(inputs.get("OT")),
                       "power_time_hours": _hours(inputs.get("PT"))}
        try:
            # FactoryDB's SOP adds std cycle time x parts per program; a program whose std cycle time is 'NA'
            # contributes 0, which lowers performance without any machine loss. Same shared view evaluation.
            if getattr(svc.repo, "covers", None) and svc.repo.covers(m, window):
                rows = svc.repo.sop_rows(m, window)
                no_std = sum(r.tpct for r in rows if str(r.std_cycle_time).strip().upper() in ("NA", "", "B", "NONE"))
                total = sum(r.tpct for r in rows)
                data["oee"]["parts_without_standard_cycle_time"] = round(no_std, 2)
                data["oee"]["parts_in_sop_rows"] = round(total, 2)
        except Exception:
            _log.warning("Counting parts without a standard cycle time failed; the OEE explanation leaves them out", exc_info=True)

    # -- downtime by reason -------------------------------------------------------------------------
    dt_res = svc.downtime([machine_id], window)
    sections["downtime"] = _section(dt_res)
    if dt_res.status == Status.SUCCESS and dt_res.data:
        d = dt_res.data
        total = d.get("total_downtime_seconds") or 0
        data["downtime"] = {
            "total_downtime_hours": _hours(total), "idle_hours": _hours(d.get("idle_seconds")),
            "alarm_hours": _hours(d.get("alarm_seconds")), "share_of_period_pct": _share(total, period_s),
            "hours_by_downtime_type": {k: _hours(v) for k, v in (d.get("seconds_by_downtime_type") or {}).items()},
            "top_reasons": [{"reason": r["name"], "code": r["code"], "hours": _hours(r["seconds"]),
                             "share_of_downtime_pct": _share(r["seconds"], total)}
                            for r in (d.get("reasons") or [])[:5] if r.get("seconds")]}

    # -- setup ---------------------------------------------------------------------------------------
    st_res = svc.setup_time([machine_id], window)
    sections["setup"] = _section(st_res)
    if st_res.status == Status.SUCCESS and st_res.data:
        data["setup"] = {"setup_hours": _hours(st_res.data.get("actual_setup_seconds")),
                         "setup_events": st_res.data.get("setup_event_count")}

    # -- alarms --------------------------------------------------------------------------------------
    from factory_data import alarms as _alarms
    if hasattr(svc.repo, "alarm_code_counts") and svc.repo._eligible(m) and svc.repo.covers(m, window):
        # per-code totals from the shared daily-view evaluation; no per-record listing is needed here
        with svc.repo.snapshot():
            al_res = _alarms._alarm_summary(svc.repo, m, machine_id, window, False)
    else:
        al_res = svc.alarm_history([machine_id], window)
    sections["alarms"] = _section(al_res)
    if al_res.status == Status.SUCCESS and al_res.data:
        d = al_res.data
        codes = d.get("by_code") or []
        data["alarms"] = {"alarm_records": d.get("alarm_count"),
                          "top_codes": [{"alarm_code": c.get("alarm_code"), "description": c.get("description"),
                                         "records": c.get("count"),
                                         "hours": _hours(c.get("duration_seconds"))} for c in codes[:3]]}

    # -- rejection -----------------------------------------------------------------------------------
    rj_res = svc.rejections([machine_id], window)
    sections["rejection"] = _section(rj_res)
    if rj_res.status == Status.SUCCESS and rj_res.data:
        data["rejection"] = {"rejected_quantity": rj_res.data.get("total_rejected")}

    data["findings"], data["possible_factors"] = _findings(data)
    if data.get("sampling_note"):
        data["findings"].append(data["sampling_note"])
    data["sections"] = sections
    data["evidence_note"] = ("Findings are recorded FactoryDB values for this machine and period. They show where "
                             "time and output were lost; they do not establish a root cause.")
    # With recorded history in the period, "no alarm records" / "no rejection entries" is a recorded fact
    # (none occurred / none were entered), not a missing section.
    history = sections.get("time_breakdown", {}).get("state") == "SUCCESS"
    data["none_recorded"] = sorted(k for k, v in sections.items()
                                   if history and k in ("alarms", "rejection") and v["state"] == "NO_DATA")
    failed = {k: v for k, v in sections.items() if v["state"] != "SUCCESS" and k not in data["none_recorded"]}
    if len(failed) == len(sections):
        first = next(iter(failed.values()))
        return _err(first.get("message") or "No section of the investigation could be computed.",
                    state=first["state"], reason_code=first.get("reason_code") or "INVESTIGATION_UNAVAILABLE",
                    data=data)
    out = {"status": "success" if not failed else "partial", "state": "SUCCESS" if not failed else "PARTIAL",
           "data": data, "message": "",
           "warnings": [f"{name}: {v.get('message')}" for name, v in failed.items() if v.get("message")]}
    if failed:
        out["reason_code"] = "INVESTIGATION_SECTIONS_UNAVAILABLE"
    return out


def _findings(data):
    findings: List[str] = []
    factors: List[str] = []
    period_h = _hours(data["period_seconds"])
    for row in data.get("time_breakdown") or []:
        if row["status_code"] == "11" or not row.get("share_of_period_pct"):
            continue
        if row["share_of_period_pct"] >= 5:
            findings.append(f"{row['state']}: {row['hours']} h ({row['share_of_period_pct']}% of the "
                            f"{period_h} h period).")
            if row["status_code"] == "B":
                factors.append("Status B (Offline) means FactoryDB recorded no power-on signal; the machine was "
                               "switched off or not communicating. Its share is excluded from power time.")
            elif row["status_code"] is None:
                factors.append("Unrecorded time has no samples at all; it may be data-collection gaps, so it is "
                               "neither downtime nor production time.")
    running = next((r for r in data.get("time_breakdown") or [] if r["status_code"] == "11"), None)
    if running:
        findings.append(f"Running: {running['hours']} h ({running['share_of_period_pct']}% of the period).")
    oee = data.get("oee")
    if oee:
        comps = {k: oee.get(k) for k in ("availability_pct", "performance_pct", "quality_pct")
                 if oee.get(k) is not None}
        if comps:
            low = min(comps, key=comps.get)
            findings.append(f"OEE {oee.get('oee_pct')}%: lowest component is {low.replace('_pct', '')} "
                            f"({comps[low]}%); availability {oee.get('availability_pct')}%, performance "
                            f"{oee.get('performance_pct')}%, quality {oee.get('quality_pct')}%.")
            if low == "performance_pct" and oee.get("standard_operating_time_hours") is not None:
                findings.append(f"Performance compares the standard time of the parts produced "
                                f"({oee['standard_operating_time_hours']} h for {oee.get('part_count')} parts) with "
                                f"the available operating time; a low value means far fewer parts were produced "
                                f"than the standard cycle times allow in that time.")
                no_std, total = oee.get("parts_without_standard_cycle_time"), oee.get("parts_in_sop_rows")
                if no_std and total:
                    findings.append(f"{no_std:g} of {total:g} counted parts belong to programs with no standard "
                                    "cycle time configured (std cycle time 'NA'); FactoryDB adds 0 standard time for "
                                    "them, which lowers performance.")
                    factors.append("Missing standard cycle times in the program configuration make performance "
                                   "(and OEE) understate the machine's real output; configure them to measure "
                                   "performance correctly.")
                else:
                    factors.append("Low performance can also come from standard cycle times configured for the "
                                   "programs that do not match actual cycle times; check the program mapping.")
    dt = data.get("downtime")
    if dt and dt.get("top_reasons"):
        top = dt["top_reasons"][0]
        findings.append(f"Downtime {dt['total_downtime_hours']} h ({dt['share_of_period_pct']}% of the period); "
                        f"largest reason: {top['reason']} {top['hours']} h ({top['share_of_downtime_pct']}% of "
                        "downtime).")
        by_type = dt.get("hours_by_downtime_type") or {}
        if oee and by_type:
            not_counted = round((by_type.get("effective") or 0) + (by_type.get("special_invalid") or 0), 2)
            if not_counted:
                findings.append(
                    f"FactoryDB availability = (AT - TGIT - TSIT - MOT) / (AT - TSIT - MOT): only downtime typed as general "
                    f"invalid (type 2: {by_type.get('general_invalid') or 0} h) lowers it. {not_counted} h of downtime is "
                    "typed effective (1) or special invalid (3) in the downtime settings, and offline time is removed "
                    f"from both terms, so availability ({oee.get('availability_pct')}%) does not reflect them.")
        if str(top.get("code")) == "999":
            factors.append("The largest downtime reason is 'Others' (code 999): operators did not assign a "
                           "specific reason, so the cause is not recorded.")
    setup = data.get("setup")
    if setup and setup.get("setup_hours"):
        findings.append(f"Setup: {setup['setup_hours']} h"
                        + (f" in {setup['setup_events']} setup episode(s)." if setup.get("setup_events") is not None
                           else "."))
    al = data.get("alarms")
    if al and al.get("top_codes"):
        c = al["top_codes"][0]
        findings.append(f"Alarms: {al['alarm_records']} alarm records; most frequent code {c['alarm_code']}"
                        + (f" ({c['description']})" if c.get("description") else "")
                        + f" with {c['records']} records ({c['hours']} h).")
    rj = data.get("rejection")
    if rj and rj.get("rejected_quantity"):
        findings.append(f"Rejected quantity: {rj['rejected_quantity']}.")
    return findings, factors
