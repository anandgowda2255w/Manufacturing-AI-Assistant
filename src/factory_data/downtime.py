"""Downtime duration and reason aggregation (P2 Day 3).

Verified FactoryDB rules
----------------------
* Idle/downtime time = ``sum(cntstatus) where status='12'`` * frequency
  (DBConnection.GetDowntime). Alarm time = status '13' (GetAlarmStatusTime).
  FactoryDB's total downtime (``lDowntime``) = idle + alarm.
* Reason time = status '12' time grouped by ``commondowntime``
  (GetTotalDowntime / GetDowntimeDetails).
* Reason codes come from ``downtimesettings`` rows with ``downtimecode != 'B'``
  and ``enable1 = true``; ``downtimetype`` is 1 effective, 2 general invalid
  (TGIT), 3 special invalid (TSIT).
* A recorded code that is not an enabled setting is rolled into code '999'
  ("Others") when '999' is an enabled setting; otherwise FactoryDB drops it.
  MFGAI applies the same roll-up but REPORTS dropped time instead of hiding it.
* Alarm time is added to reason code '4' only when '4' is an enabled setting.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from .common import finish, prepare
from .results import Result
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:daily views (status 12/13, commondowntime), downtimesettings"
SENTINELS = {"NA", "B", "-1", ""}


@dataclass
class ReasonEntry:
    code: str
    name: str
    type: int
    seconds: int


def typed_downtime(repo, m, window: TimeWindow, alarm_seconds: int, *, by_code=None):
    """Port of DBConnection.GetDowntimeDetails (reason entries with type)."""
    settings = {s.code: s for s in repo.downtime_settings()}
    by_code = repo.downtime_seconds_by_code(m, window) if by_code is None else by_code
    entries: Dict[str, ReasonEntry] = {}
    others = 0
    dropped: Dict[str, int] = {}
    sentinel: Dict[str, int] = {}
    unmapped: Dict[str, int] = {}
    for code, secs in by_code.items():
        if str(code).strip().upper() in SENTINELS:
            sentinel[str(code)] = secs
        if code in settings:
            s = settings[code]
            entries[code] = ReasonEntry(code, s.name, s.type, secs)
        else:
            unmapped[code] = secs
            others += secs
            if "999" in settings:
                s = settings["999"]
                entries["999"] = ReasonEntry("999", s.name, s.type, others)
            else:
                dropped[code] = secs
    # a recorded '999' (Others) is itself an enabled code handled above
    alarm_attributed = False
    if "4" in entries:
        entries["4"].seconds += alarm_seconds
        alarm_attributed = True
    elif "4" in settings:
        s = settings["4"]
        entries["4"] = ReasonEntry("4", s.name, s.type, alarm_seconds)
        alarm_attributed = True
    return entries, dropped, sentinel, unmapped, alarm_attributed


def get_downtime(repo, machine_id: str, window: TimeWindow) -> Result:
    # FactoryDB exposes a separate raw-history overload for downtime details. Use
    # it for the entire requested window if any day view is missing; mixing
    # view and raw counts would double-count samples on overlapping boundaries.
    prep = prepare(repo, machine_id, window, allow_missing_views=True)
    if prep.failure:
        return prep.failure
    m = prep.machine
    # PostgreSQL repositories with the verified inline fallback report missing
    # daily-view dates in ``fallback_days``. Repositories without that fallback
    # use ``missing_days``. Both cases must select one raw-history aggregate for
    # the complete window; mixing per-day views with raw rows double-counts the
    # inclusive boundary samples.
    direct_fallback = bool(prep.fallback_days or prep.missing_days) and m.history_type == 1
    if direct_fallback and getattr(repo, "covers", None) and repo.covers(m, window):
        # MFGAI aggregates of FactoryDB's daily views cover this window: FactoryDB's normal view-based path,
        # read from mfgai_app, instead of a full raw-history scan (122 s for HMC-2's whole history).
        direct_fallback = False
    source = ("factory:machinerealtimehistory direct count (status 12/13, commondowntime), "
              "downtimesettings" if direct_fallback else SOURCE)
    try:
        if direct_fallback:
            direct = repo.direct_history_downtime(m, window)
            diag = direct["status_seconds_by_status"]
            by_code = direct["downtime_seconds_by_code"]
            idle, alarm = diag.get("12", 0), diag.get("13", 0)
        else:
            idle = repo.status_seconds(m, window, "12")
            alarm = repo.status_seconds(m, window, "13")
            diag = repo.status_seconds_by_status(m, window)
            by_code = None
        if not diag:
            if direct_fallback:
                return Result.unavailable(
                    "Raw history rows exist, but none have a usable status value for FactoryDB's direct downtime "
                    "calculation. Zero downtime was not reported.",
                    reason_code="HISTORY_STATUS_UNAVAILABLE", source=source,
                    window=(window.start, window.end))
            return Result.no_data("No history was recorded for that machine and period.",
                                  source=source, window=(window.start, window.end))
        entries, dropped, sentinel, unmapped, alarm_attr = typed_downtime(
            repo, m, window, alarm, by_code=by_code)
    except Exception as exc:
        return Result.error(f"Downtime data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=source)

    by_type = {1: 0, 2: 0, 3: 0}
    reasons: List[dict] = []
    for e in sorted(entries.values(), key=lambda x: (-x.seconds, x.code)):
        reasons.append({"code": e.code, "name": e.name, "type": e.type, "seconds": e.seconds})
        by_type[e.type] = by_type.get(e.type, 0) + e.seconds

    warnings: List[str] = []
    if direct_fallback:
        warnings.append("FactoryDB's direct machinerealtimehistory downtime path was used because daily report views "
                        "were missing or outside the active search_path. It counts status samples and status-12 "
                        "commondowntime samples using the configured history frequency and inclusive timestamp "
                        "bounds; FactoryDB's direct path does not apply downtimesettings.delaytime.")
    recorded = sum(diag.values())
    if m.history_type == 1 and recorded < window.seconds:
        warnings.append(f"Recorded coverage is {recorded} s of the {window.seconds} s period; "
                        "unrecorded time is not counted as downtime.")
    if dropped:
        warnings.append("Downtime with codes that are not enabled settings and no 'Others' (999) "
                        f"code configured was left out of the reason list: {dropped}.")
    if sentinel:
        warnings.append(f"Sentinel reason codes found: {sentinel}.")
    if alarm and not alarm_attr:
        warnings.append("Alarm time exists but reason code '4' is not an enabled downtime setting, "
                        "so it is not attributed to a reason.")
    if m.history_type == 2:
        warnings.append("History type 2 (raw data) machine: FactoryDB's typed-downtime function only "
                        "reads daily views, so this reason split uses the raw-data equivalent.")

    data = {
        "machine_id": machine_id, "machine_name": m.machine_name,
        "total_downtime_seconds": idle + alarm,
        "idle_seconds": idle, "alarm_seconds": alarm,
        "reasons": reasons,
        "seconds_by_downtime_type": {"effective": by_type[1], "general_invalid": by_type[2],
                                     "special_invalid": by_type[3]},
        "unmapped_codes": unmapped, "sentinel_codes": sentinel,
        "unattributed_seconds": sum(dropped.values()),
        "recorded_seconds": recorded, "period_seconds": window.seconds,
        "status_seconds_by_status": {str(k): int(v) for k, v in diag.items()},
    }
    result = Result.success(data, source=source, warnings=warnings,
                            window=(window.start, window.end))
    if direct_fallback:
        # This result covers the complete requested timestamp window from one
        # raw-history aggregate; missing materialized days do not make it partial.
        return result
    return finish(result, prep, window)
