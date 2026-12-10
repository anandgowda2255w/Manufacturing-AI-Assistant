"""Production aggregation and counter edge cases (P2 Day 1, Tasks 3-4).

Verified FactoryDB rules (DBConnection.GetTimeAndPartCountDetailsMaterilizedView,
GetSOPDetails, FactoryAppLibrary CreateMachineView, MqttServerClass):

* Part count comes from FactoryDB's per-day materialized-view SELECT. MFGAI reads
  the materialized views when complete and runs the exact same source SELECT over
  raw history when any requested view is missing. Each result is a 15-minute
  bucket; ``tpct`` = next counter value - current counter value within the bucket.
* An interval counts only when ``0 <= tpct < othersettings.maxdiffpartcount``.
  So counter decreases/resets (tpct < 0) and counter jumps (tpct >= max) are
  EXCLUDED from the total, not converted. (The ingest app also resets
  per-message deltas to 0 for negative/oversized deltas.)
* The counted sum is multiplied by ``yieldcoefficient`` per run of identical
  status/program/product/work-order/std-cycle-time.
* ``currentpartcounttotal`` is forward-filled across 'B'/'NA'/blank readings
  inside the view (missing counter readings never become negative output).
* Period filter is ``startTime BETWEEN start AND end`` (inclusive), i.e. a
  bucket is included when its START is in the period.

NOT reproduced (U-01): the PartCountQuery
endpoint of FactoryDB turns a counter decrease into 1; the report path used by
MFGAI (GetTimeAndPartCountDetailsMaterilizedView) excludes it instead. MFGAI
follows the report path because it is the one OEE/reporting uses.
"""
from __future__ import annotations

import math
from typing import Dict, List

from .common import finish, prepare
from .results import Result
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:CreateMachineView daily calculation, devicesettings"


def get_production(repo, machine_id: str, window: TimeWindow, *, by_program: bool = True) -> Result:
    prep = prepare(repo, machine_id, window)
    if prep.failure:
        return prep.failure
    m = prep.machine
    try:
        tpc = repo.time_and_part_count(m, window)
        if tpc is None:
            return Result.no_data("No production records match that machine and period.",
                                  source=SOURCE, window=(window.start, window.end))
        diag = repo.counter_diagnostics(m, window)
        sop = repo.sop_rows(m, window) if by_program else []
    except ValueError as exc:
        return Result.invalid(str(exc), reason_code="UNSUPPORTED_MACHINE_CONFIGURATION")
    except Exception as exc:
        return Result.error(f"Production data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)

    if tpc.tpct is None or (diag.intervals and diag.null_intervals == diag.intervals):
        # Every interval lacks a counter delta (e.g. VC-9: status 'B' Offline, counter 'B'/'NA' all period).
        # FactoryDB's SQL sums this to 0; MFGAI reports it as missing counter data, not as zero production.
        return Result.partial(
            {"machine_id": machine_id, "part_count": None}, "COUNTER_READINGS_MISSING",
            "Records exist but contain no valid part-counter readings, so production cannot be "
            "established.", source=SOURCE,
            window=(window.start, window.end))

    warnings: List[str] = []
    if diag.negative_intervals:
        warnings.append(f"{diag.negative_intervals} interval(s) with a counter decrease/reset were "
                        "excluded from the total (FactoryDB rule: tpct < 0 is ignored).")
    if diag.jump_intervals:
        warnings.append(f"{diag.jump_intervals} interval(s) with a counter jump of "
                        f"{repo.settings.max_diff_part_count} or more were excluded "
                        "(FactoryDB rule: tpct >= MaxDiffPartCount is ignored).")
    if diag.null_intervals:
        warnings.append(f"{diag.null_intervals} interval(s) had no counter delta (missing reading).")
    recorded = diag.sampled_seconds
    if m.history_type == 1 and recorded < window.seconds:
        warnings.append(f"Recorded coverage is {recorded} s of the {window.seconds} s period; the "
                        "missing time is not counted as zero production.")
    if tpc.tpct != int(tpc.tpct):
        warnings.append("The part count is fractional because the yield coefficient is not 1; "
                        "no rounding has been applied.")

    programs: List[Dict] = []
    for r in sop:
        programs.append({"program": r.program, "product_id": r.product_id,
                         "work_order_id": r.work_order_id, "std_cycle_time": r.std_cycle_time,
                         "part_count": r.tpct, "yield_coefficient": r.yield_coefficient})

    data = {
        "machine_id": machine_id, "machine_name": m.machine_name,
        "part_count": int(tpc.tpct) if tpc.tpct == int(tpc.tpct) else tpc.tpct,
        "by_program": programs,
        "counter_quality": {
            "intervals": diag.intervals, "counted_intervals": diag.counted_intervals,
            "excluded_decrease_or_reset": diag.negative_intervals,
            "excluded_jump": diag.jump_intervals, "missing_counter_delta": diag.null_intervals,
            "recorded_seconds": recorded, "period_seconds": window.seconds,
        },
        "period_rule": "A 15-minute bucket is included when its start lies in the period "
                       "(inclusive); buckets are not split at the period boundary.",
    }
    res = Result.success(data, source=SOURCE, warnings=warnings, window=(window.start, window.end))
    return finish(res, prep, window)
