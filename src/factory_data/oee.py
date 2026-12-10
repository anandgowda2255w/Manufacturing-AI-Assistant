"""OEE / utilisation (P2 Day 2).

Everything here reproduces FactoryWebAPI ``Utility.cs`` (the OEE report block
that follows ``GetSOPDetails``) and ``OEEController.cs``. Verified definitions
(seconds throughout):

AT    available time = window length in seconds.
PT    power-on time (power time), capped at AT.      [tpt]
CT    cutting time, capped at AT.                    [tct]
OT    operation time, capped at AT.                  [tot]
MOT   machine off time = AT - PT.
TGIT  total general invalid time = sum of downtime with downtimetype 2.
TSIT  total special invalid time = sum of downtime with downtimetype 3.
SOP   sum over (program, product, work order, std cycle time) of
      cycle-time-seconds * round_half_even(tpct); rows whose std cycle time is
      'NA' are skipped. Std cycle time text is parsed from tokens like '1H2M30S'.
Parts quality basis:
      OeePerfCalc != 1 and SOP rows exist -> sum(ceil(round_half_even(tpct) * yield))
      otherwise -> the part count of the time/part-count query.

Formulas (no substitution of generic formulas):
  temp         = AT - TGIT - TSIT - MOT
  Availability = temp / (AT - TSIT - MOT)            NaN/Inf -> 0, negative -> 0
  Performance  = SOP / temp          (OeePerfCalc != 1)  NaN/Inf -> 0, negative -> 0
               = OT / PT             (OeePerfCalc == 1)
  Quality      = 1 if parts == 0 else (parts - rejected) / parts   NaN/Inf -> 0, negative -> 0
  OEE          = Availability * Performance * Quality
  Uptime       = (AT - TSIT) / AT                    NaN/Inf -> 0
  Utilisation  = OT / PT * 100            (0 when PT == 0)
  Effective    = CT / PT * 100            (0 when PT == 0)
  Capacity     = (OT + min(setup + load/unload, downtime)) / PT * 100  (0 when PT == 0)

Where FactoryDB's own result is undefined (OeePerfCalc == 1 with PT == 0 gives
NaN) MFGAI does not invent a value: Performance and OEE are None and the
result is PARTIAL with reason ``PERFORMANCE_UNDEFINED``.

Current-period rule: if the period has not ended, the result is computed from
the records available up to now, is marked ``is_final=False`` (PARTIAL,
reason ``PERIOD_IN_PROGRESS``) and its data freshness is checked; it is never
reported as a final OEE.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Callable, Dict, List, Optional

from .common import clean_ratio, finish, prepare
from .downtime import typed_downtime
from .results import DataClass, Result, Status
from .dotnet_compat import dotnet_round, to_int64
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:CreateMachineView daily calculation, devicesettings, downtimesettings, rejectioncountdb"

_TOKEN = re.compile(r"(\d+)\s*([HMS])")


def parse_std_cycle_seconds(text: str) -> int:
    """Port of Utility.GetSecondsFromStdCyclTime ('1H2M30S' -> 3750). A string with
    no H/M/S tokens yields 0, as in FactoryDB."""
    h = m = s = 0
    for num, unit in _TOKEN.findall(str(text)):
        if unit == "H":
            h = int(num)
        elif unit == "M":
            m = int(num)
        else:
            s = int(num)
    return h * 3600 + m * 60 + s


@dataclass
class OeeInputs:
    at: float
    pt: float
    ct: float
    ot: float
    tgit: float
    tsit: float
    sop: float
    parts_for_quality: float
    rejected: float
    oee_perf_calc: int
    downtime_total: float = 0.0
    setup_seconds: Optional[float] = 0.0
    load_unload_seconds: Optional[float] = 0.0


@dataclass
class OeeComponents:
    availability: float
    performance: Optional[float]
    quality: float
    oee: Optional[float]
    uptime: float
    utilisation: float
    effective_utilisation: float
    capacity_utilisation: Optional[float]
    mot: float
    flags: List[str]


def compute_oee(i: OeeInputs) -> OeeComponents:
    """Pure FactoryDB OEE/utilisation arithmetic (see module docstring)."""
    flags: List[str] = []
    at = float(i.at)
    pt = min(float(i.pt), at)
    ct = min(float(i.ct), at)
    ot = min(float(i.ot), at)
    mot = at - pt
    uptime = clean_ratio(at - i.tsit, at)
    temp = at - i.tgit - i.tsit - mot
    availability = clean_ratio(temp, at - i.tsit - mot)
    if i.oee_perf_calc == 1:
        performance: Optional[float]
        if pt == 0:
            performance = None
            flags.append("PERFORMANCE_UNDEFINED")
        else:
            performance = ot / pt
    else:
        performance = clean_ratio(i.sop, temp)
    quality = 1.0 if i.parts_for_quality == 0 else clean_ratio(
        i.parts_for_quality - i.rejected, i.parts_for_quality)
    if availability < 0:
        availability = 0.0
    if performance is not None and performance < 0:
        performance = 0.0
    if quality < 0:
        quality = 0.0
    oee = None if performance is None else availability * performance * quality
    if pt == 0:
        flags.append("POWER_TIME_ZERO")
    util = 0.0 if pt == 0 else ot / pt * 100.0
    eff = 0.0 if pt == 0 else ct / pt * 100.0
    if i.setup_seconds is None or i.load_unload_seconds is None:
        cap = None                                    # inputs unavailable (not zero)
        flags.append("CAPACITY_UTILISATION_UNAVAILABLE")
    else:
        cap_dt = min(i.setup_seconds + i.load_unload_seconds, i.downtime_total)
        cap = 0.0 if pt == 0 else (ot + cap_dt) / pt * 100.0
    return OeeComponents(availability, performance, quality, oee, uptime, util, eff, cap, mot, flags)


def _round_half_even(x: float) -> int:
    """Convert.ToInt64 (round half to even)."""
    return to_int64(x)


def _sop_and_parts(rows, parts_fallback: float, perf_calc: int, warnings: List[str]):
    """Port of the SOP loop in Utility.cs. A row whose cycle time is 'NA' contributes 0 to SOP, as in FactoryDB's
    report. (A MFGAI fallback to the Program Mapping Sheet was removed on 24 Nov 2026: it made performance and OEE
    differ from FactoryDB's OEE screen - HMC -2 on 12 Nov 2026: 65.57% vs FactoryDB's 52.24%.)"""
    if perf_calc == 1 or not rows:
        return 0.0, parts_fallback
    sop, parts, na_programs = 0.0, 0, set()
    for r in rows:
        n = _round_half_even(r.tpct)
        parts += int(math.ceil(n * r.yield_coefficient))
        std = str(r.std_cycle_time)
        if std == "NA" and n:
            na_programs.add(str(r.program))
        if std != "NA":
            secs = parse_std_cycle_seconds(std)
            if secs == 0 and n:
                warnings.append(f"Std cycle time '{std}' for program '{r.program}' "
                                "could not be parsed (no H/M/S units); it contributes 0 to SOP.")
            sop += secs * n
    if na_programs:
        warnings.append("Program(s) " + ", ".join(sorted(na_programs)) + " have no standard cycle time ('NA') in the "
                        "recorded history, so their parts add nothing to performance, as in FactoryDB's report.")
    return sop, float(parts)


NO_SIGNAL_WARNING = ("No valid power-on time or part-counter reading in the period: every record is marked 'B' or "
                     "'NA' (no signal from the machine). As in FactoryDB's report, power time and parts count as 0.")


def collect_inputs(repo, m, window: TimeWindow, warnings: List[str]):
    """Gather every OEE input from the repository. Returns (OeeInputs, tpc) or a Result."""
    s = repo.settings
    s.require_oee_perf_calc()            # no guessing: a missing OeePerfCalc is a configuration error
    tpc = repo.time_and_part_count(m, window)
    if tpc is None:
        return Result.no_data("No production/time records match that machine and period.",
                              source=SOURCE, window=(window.start, window.end))
    if not tpc.tpt and not tpc.tpct:
        # No power-on time and no parts (every row 'B' / 'NA': the machine sent no signal). FactoryDB's report converts
        # the NULL sums to 0 (ConvertToLong(DBNull) = 0), so its OEE screen shows availability 0, performance 0,
        # quality 100 % and OEE 0 for such a period; the same values are calculated here, with the reason kept.
        warnings.append(NO_SIGNAL_WARNING)
        tpc = replace(tpc, tpt=tpc.tpt or 0.0, tct=tpc.tct or 0.0, tot=tpc.tot or 0.0, tpct=tpc.tpct or 0.0)
    if tpc.tpt is None or tpc.tot is None or tpc.tct is None or tpc.tpct is None:
        return Result.partial(
            {"machine_id": m.machine_id}, "TIME_OR_COUNTER_READINGS_MISSING",
            "Records exist but power/cutting/operation time or part-counter readings are "
            "missing, so OEE cannot be established.", source=SOURCE,
            window=(window.start, window.end))
    at = float(window.seconds)
    alarm = repo.status_seconds(m, window, "13")
    idle = repo.status_seconds(m, window, "12")
    entries, *_ = typed_downtime(repo, m, window, alarm)
    tgit = float(sum(e.seconds for e in entries.values() if e.type == 2))
    tsit = float(sum(e.seconds for e in entries.values() if e.type == 3))
    # U-08 (approved: reproduce FactoryDB): GetTotalDowntimeWithCode is called WITHOUT a history type in the OEE
    # block, so setup and load/unload seconds always come from the DAILY VIEWS, even for raw-data machines.
    # When a view is absent, the repository evaluates FactoryDB's source view SELECT
    # read-only against machinerealtimehistory; it does not substitute a new formula.
    setup = load = None
    try:
        setup = repo.downtime_seconds_for_code(m, window, "2", history_type=1)
        load = repo.downtime_seconds_for_code(m, window, "3", history_type=1)
    except LookupError:
        warnings.append("Setup and load/unload downtime are read from FactoryDB's daily view calculation (FactoryDB "
                        "rule), but its views and source-backed query were unavailable; capacity utilisation is "
                        "unavailable.")
    sop_rows = repo.sop_rows(m, window)
    sop, parts = _sop_and_parts(sop_rows, float(_round_half_even(tpc.tpct)), s.oee_perf_calc, warnings)
    rejected = repo.rejection_total(m.machine_id, window)
    if rejected is None:
        rejected = 0
        warnings.append("No rejection records exist for the period; rejected count is taken as 0, "
                        "as FactoryDB does (rejections are manual entries).")
    # FactoryDB: lPT/lCT/lOT/lPCT = ConvertToLong(...) = Convert.ToInt64 -> round half to even (Utility.cs:827-830)
    return OeeInputs(at, _round_half_even(tpc.tpt), _round_half_even(tpc.tct), _round_half_even(tpc.tot),
                     tgit, tsit, sop, parts, float(rejected),
                     s.oee_perf_calc, float(idle + alarm),
                     None if setup is None else float(setup), None if load is None else float(load)), tpc


def _pct(x: Optional[float]) -> Optional[float]:
    """FactoryDB: Math.Round(x * 100.0, 2) (.NET algorithm, see dotnet_compat)."""
    return None if x is None else dotnet_round(x * 100.0, 2)


def get_oee(repo, machine_id: str, window: TimeWindow, *,
            now: Callable[[], datetime] = datetime.now) -> Result:
    """OEE, availability, performance, quality and utilisation for a machine and period."""
    current = now()
    if window.start >= current:
        return Result.invalid("The period has not started yet, so no OEE exists for it.",
                              reason_code="PERIOD_IN_FUTURE")
    in_progress = window.end > current
    eff_window = TimeWindow(window.start, current) if in_progress else window

    prep = prepare(repo, machine_id, eff_window)
    if prep.failure:
        return prep.failure
    m = prep.machine
    warnings: List[str] = []
    try:
        got = collect_inputs(repo, m, eff_window, warnings)
        if isinstance(got, Result):
            return got
        inputs, tpc = got
        newest = repo.latest_history_timestamp(machine_id) if in_progress else None
    except ValueError as exc:
        return Result.invalid(str(exc), reason_code="UNSUPPORTED_MACHINE_CONFIGURATION")
    except Exception as exc:
        return Result.error(f"OEE inputs could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)

    c = compute_oee(inputs)
    data = {
        "machine_id": machine_id, "machine_name": m.machine_name,
        "availability": c.availability, "performance": c.performance, "quality": c.quality,
        "oee": c.oee,
        "availability_pct": _pct(c.availability), "performance_pct": _pct(c.performance),
        "quality_pct": _pct(c.quality), "oee_pct": _pct(c.oee),
        "uptime_pct": _pct(c.uptime),
        "utilisation_pct": dotnet_round(c.utilisation, 2),
        "effective_utilisation_pct": dotnet_round(c.effective_utilisation, 2),
        "capacity_utilisation_pct": None if c.capacity_utilisation is None else dotnet_round(c.capacity_utilisation, 2),
        "inputs_seconds": {"AT": inputs.at, "PT": min(inputs.pt, inputs.at),
                           "CT": min(inputs.ct, inputs.at), "OT": min(inputs.ot, inputs.at),
                           "MOT": c.mot, "TGIT": inputs.tgit, "TSIT": inputs.tsit,
                           "SOP": inputs.sop, "downtime": inputs.downtime_total,
                           "setup": inputs.setup_seconds, "load_unload": inputs.load_unload_seconds},
        "part_count_total": inputs.parts_for_quality, "rejected_count": inputs.rejected,
        "oee_perf_calc": inputs.oee_perf_calc,
        "rounding": "PT/CT/OT/part count: Convert.ToInt64 (half-to-even). Percentages: .NET Core 3.1 "
                    "Math.Round(x*100, 2) emulated in dotnet_compat (verified algorithm).",
    }
    data["no_signal"] = NO_SIGNAL_WARNING in warnings
    warnings.append("Part-count and time inputs use 15-minute daily-view buckets selected by "
                    "bucket start time (FactoryDB rule).")

    if "PERFORMANCE_UNDEFINED" in c.flags:
        return Result.partial(
            data, "PERFORMANCE_UNDEFINED",
            "Performance (OeePerfCalc=1) is operation time / power time and power time is 0, "
            "so performance and OEE are undefined. FactoryDB produces NaN here.",
            source=SOURCE, warnings=warnings, data_class=DataClass.HISTORICAL,
            window=(window.start, window.end))
    if (inputs.oee_perf_calc != 1 and inputs.sop == 0 and inputs.parts_for_quality > 0
            and c.performance is not None and c.performance == 0):
        # Explains FactoryDB's own result; the value is not changed.
        warnings.append("Performance is 0% because none of the programs run in this period has a usable standard "
                        "cycle time in FactoryDB (std cycle time 'NA' or without H/M/S units), so the standard "
                        "operating time (SOP) is 0. This reflects missing cycle-time configuration, not "
                        "necessarily zero machine performance.")
        data["performance_basis_missing"] = True
    res = Result.success(data, source=SOURCE, warnings=warnings,
                         window=(window.start, eff_window.end))
    res = finish(res, prep, eff_window)
    if res.status == Status.PARTIAL and res.reason_code:
        data["coverage_reason"] = res.reason_code         # kept when the in-progress rule below relabels it
    if prep.no_history_days:
        data["days_without_records"] = len(prep.no_history_days)
        data["requested_days"] = len(eff_window.coverage_days())
    if in_progress:
        # a period that is still running is never a final OEE
        stale_after = repo.settings.effective_stale_after_seconds()
        reason, msg = "PERIOD_IN_PROGRESS", ("The period has not ended; these values cover "
                                              f"{window.start} to {eff_window.end} and are not a final OEE.")
        if newest is None or stale_after is None:
            reason = "FRESHNESS_UNDETERMINED"
            msg += " Data freshness could not be confirmed."
        elif (current - newest).total_seconds() > stale_after:
            reason = "DATA_STALE"
            data["newest_record_age_seconds"] = int((current - newest).total_seconds())
            data["stale_after_seconds"] = stale_after
            msg += f" The newest record is {int((current - newest).total_seconds())} s old " \
                   f"(limit {stale_after} s), so the figures do not reflect now."
        res.status = Status.PARTIAL
        res.is_final = False
        res.reason_code = reason
        res.data_class = DataClass.MIXED
        res.message = msg
        res.window_end = window.end
    return res


def get_utilisation(repo, machine_id: str, window: TimeWindow, *,
                    now: Callable[[], datetime] = datetime.now) -> Result:
    """Utilisation and related time metrics (same verified inputs as OEE)."""
    r = get_oee(repo, machine_id, window, now=now)
    if r.data is None:
        return r
    if r.reason_code == "PERFORMANCE_UNDEFINED":
        # utilisation does not depend on performance, so it is still a complete result
        r.status, r.is_final, r.reason_code, r.message = Status.SUCCESS, True, None, ""
    keep = {k: r.data[k] for k in (
        "machine_id", "machine_name", "utilisation_pct", "effective_utilisation_pct",
        "capacity_utilisation_pct", "uptime_pct", "inputs_seconds", "oee_perf_calc") if k in r.data}
    r.data = keep
    return r
