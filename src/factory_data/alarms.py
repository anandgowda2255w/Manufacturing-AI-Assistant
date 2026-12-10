"""Alarm history using FactoryDB's history-type-specific GetAlarmCount rules.

Approved rules
--------------
* History type 1 counts each daily-view row with status 13 except alarm code NA/-1.
* History type 2 counts FactoryDB's gap-and-island groups of status-13 rows, excluding codes B/-1.
* FactoryDB reads ``status``; MFGAI does not substitute ``orgstatus``.
* Sentinel codes keep FactoryDB's per-history-type exclusion: type 1 ignores 'NA' and '-1'; type 2 ignores 'B' and '-1'.
* ``alarmsettings`` supplies descriptions and per-code ignore flags; ignored codes are hidden unless requested.
* Durations = samples x the sample frequency (mqttserversettings / devicerawdatasettings).
* An episode whose last row is the machine's newest history row is flagged ``open_at_last_record`` (historical fact;
  whether an alarm is active *now* needs the live status provider).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Dict, List

from .common import finish, prepare
from .errors import describe_error, error_code
from .results import Result
from .window import TimeWindow

SOURCE = "factory:daily views / machinerawdata (alarm history), alarmsettings"
EXCLUDED_T1 = {"NA", "-1"}
EXCLUDED_T2 = {"B", "-1"}
# Longer type-1 windows are answered from per-code record counts (MFGAI day cache): HMC-2 records millions of
# status-13 rows over its history, which cannot usefully be listed one by one.
SUMMARY_AFTER_DAYS = 31


def _alarm_summary(repo, m, machine_id: str, window: TimeWindow, include_ignored: bool) -> Result:
    """Same counting rule and per-code totals as get_alarm_history, without listing every record."""
    try:
        if not repo.machine_history_rows_exist(m, window):
            return Result.no_data("No history was recorded for that machine and period.", source=SOURCE,
                                  window=(window.start, window.end))
        counts = repo.alarm_code_counts(m, window)
        settings = {a.code: a for a in repo.alarm_settings(m.brand_id)}
        freq = int(repo.settings.frequency_seconds)
    except Exception as exc:
        return Result.error(f"Alarm data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)
    by_code, ignored_n, warnings = [], 0, []
    for code, c in counts.items():
        st = settings.get(code)
        if st and st.ignore and not include_ignored:
            ignored_n += c["count"]
            continue
        by_code.append({"alarm_code": code, "description": st.description if st else None,
                        "count": c["count"], "episodes": c["count"], "duration_seconds": c["count"] * freq,
                        "first_record": c["first"].isoformat(), "last_record": c["last"].isoformat()})
    if not by_code and not ignored_n:
        return Result.no_data("No alarm records match that machine and period.", source=SOURCE,
                              window=(window.start, window.end))
    undescribed = sorted(d["alarm_code"] for d in by_code if d["description"] is None)
    if undescribed:
        warnings.append("No description is configured for alarm code(s): " + ", ".join(undescribed) + ".")
    if ignored_n:
        warnings.append(f"{ignored_n} record(s) are hidden because their alarm code is set to be ignored.")
    warnings.append(f"For periods over {SUMMARY_AFTER_DAYS} days alarms are summarised per code; individual "
                    "records are not listed.")
    total = sum(d["count"] for d in by_code)
    data = {"machine_id": machine_id, "machine_name": m.machine_name, "history_type": m.history_type,
            "alarm_count": total, "event_count": total, "episodes": [], "events": [], "records_listed": False,
            "counting_unit": "records",
            "by_code": sorted(by_code, key=lambda x: (-x["episodes"], x["alarm_code"])),
            "ignored_episode_count": ignored_n, "machine_ignores_alarms": m.ignore_alarms,
            "counting_rule": "one status-13 daily-view record per count (excluding NA/-1)",
            "status_source": "status", "status_source_reason": "FactoryDB GetAlarmCount reads status",
            "source_table": "machinerealtimehistory",
            "difference_from_factory_data": "Alarm counts use FactoryDB's status and history-type counting rules.",
            "current_alarm_note": "This is alarm HISTORY. Whether an alarm is active right now needs the live status "
                                  "provider (MFGAI_LIVE_STATUS=database)."}
    return Result.success(data, source=SOURCE, warnings=warnings, window=(window.start, window.end))


def get_alarm_history(repo, machine_id: str, window: TimeWindow, *, include_ignored: bool = False,
                      use_orgstatus: str = "auto") -> Result:
    prep = prepare(repo, machine_id, window, needs_views=False)
    if prep.failure:
        return prep.failure
    m = prep.machine
    if (m.history_type == 1 and len(window.days()) > SUMMARY_AFTER_DAYS
            and hasattr(repo, "alarm_code_counts") and repo._eligible(m)):
        return _alarm_summary(repo, m, machine_id, window, include_ignored)
    try:
        eps = repo.alarm_episodes(m, window, use_orgstatus)
        settings = {a.code: a for a in repo.alarm_settings(m.brand_id)}
        snap = repo.settings
        freq = snap.frequency_seconds if m.history_type == 1 else snap.require_raw_frequency()
        latest = getattr(repo, "latest_alarm_history_timestamp", None)
        newest = latest(m) if latest else repo.latest_history_timestamp(machine_id)
    except Exception as exc:
        return Result.error(f"Alarm data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)

    warnings: List[str] = []
    if eps.rows == 0:
        return Result.no_data("No history was recorded for that machine and period.", source=SOURCE,
                              window=(window.start, window.end))

    excluded = EXCLUDED_T1 if m.history_type == 1 else EXCLUDED_T2
    events, ignored = [], []
    for e in eps.episodes:
        if e.alarm_code in excluded:
            continue
        st = settings.get(e.alarm_code)
        ev = {"alarm_code": e.alarm_code, "description": st.description if st else None, "described": st is not None,
              "start": e.start.isoformat(), "end": e.end.isoformat(), "samples": e.samples,
              "duration_seconds": e.samples * int(freq), "ignored_by_setting": bool(st and st.ignore),
              "open_at_last_record": bool(newest is not None and e.end >= newest - timedelta(seconds=int(freq)))}
        (ignored if ev["ignored_by_setting"] else events).append(ev)
    shown = sorted(events + (ignored if include_ignored else []), key=lambda x: x["start"])
    if not shown and not ignored:
        res = Result.no_data("No alarm records match that machine and period.", source=SOURCE,
                             window=(window.start, window.end))
        res.warnings = warnings
        return res

    by_code: Dict[str, dict] = {}
    for e in shown:
        d = by_code.setdefault(e["alarm_code"], {"alarm_code": e["alarm_code"], "description": e["description"],
                                                 "count": 0, "episodes": 0, "duration_seconds": 0})
        d["count"] += 1
        d["episodes"] += 1
        d["duration_seconds"] += e["duration_seconds"]
    undescribed = sorted({e["alarm_code"] for e in shown if not e["described"]})
    if undescribed:
        warnings.append("No description is configured for alarm code(s): " + ", ".join(undescribed) + ".")
    if ignored and not include_ignored:
        warnings.append(f"{len(ignored)} episode(s) are hidden because their alarm code is set to be ignored.")

    data = {
        "machine_id": machine_id, "machine_name": m.machine_name, "history_type": m.history_type,
        "alarm_count": len(shown), "episodes": shown, "event_count": len(shown), "events": shown,
        "counting_unit": "records" if m.history_type == 1 else "groups",
        "by_code": sorted(by_code.values(), key=lambda x: (-x["episodes"], x["alarm_code"])),
        "ignored_episode_count": len(ignored), "machine_ignores_alarms": m.ignore_alarms,
        "counting_rule": ("one status-13 daily-view record per count (excluding NA/-1)" if m.history_type == 1
                          else "FactoryDB status-13 gap-and-island groups (excluding B/-1)"),
        "status_source": eps.status_source, "status_source_reason": eps.source_note,
        "source_table": eps.source_table,
        "difference_from_factory_data": "Alarm counts use FactoryDB's status and history-type counting rules.",
        "current_alarm_note": "This is alarm HISTORY. Whether an alarm is active right now needs the live status "
                              "provider (MFGAI_LIVE_STATUS=database).",
    }
    return finish(Result.success(data, source=SOURCE, warnings=warnings, window=(window.start, window.end)),
                  prep, window)
