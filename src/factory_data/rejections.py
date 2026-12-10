"""Rejection totals and reason-wise aggregation (P2 Day 6, Tasks 2-4).

Authoritative source (verified): ``rejectioncountdb`` - manual operator entries
(timestamp1, shiftid, machineid, mainprogramname, rejectedcount, rejectionname,
userid) written by FactoryDB's InsertRejectCount. Reason descriptions come from the
``rejection`` table (rejectionname -> description).

* Total = SUM(rejectedcount) over ``timestamp1 BETWEEN start AND end``
  (DBConnection.GetRejetedCount). FactoryDB returns 0 when nothing matches; MFGAI
  returns NO_DATA because "no rejection entries" is not the same as "0 rejected".
  (The OEE module still treats it as 0 for Quality, exactly as FactoryDB does,
  and says so.)
* Reason-wise list = inner join with ``rejection`` (DailyUtilController.GetRejectionList).
  Rows whose reason is not in ``rejection`` are not in that list but ARE in the
  total; MFGAI reports the difference as ``unmatched_reason_quantity``.
* Double counting: ERP order-level rejections (``productionoutfile.sctrejectionqty``)
  are a different record of the same physical event class and are NEVER added to
  this total. They are reported separately by the orders module.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from .common import prepare
from .results import Result
from .errors import describe_error, error_code
from .window import TimeWindow

SOURCE = "factory:rejectioncountdb, rejection"


def get_rejections(repo, machine_id: str, window: TimeWindow, *, shift_id: Optional[int] = None,
                   program: Optional[str] = None) -> Result:
    prep = prepare(repo, machine_id, window, needs_views=False)
    if prep.failure:
        return prep.failure
    try:
        rows = repo.rejection_rows(machine_id, window, shift_id, program)
        total_all = repo.rejection_total(machine_id, window) if (shift_id is None and program is None) else None
    except Exception as exc:
        return Result.error(f"Rejection data could not be read: {describe_error(exc)}",
                            reason_code=error_code(exc), source=SOURCE)

    # ``None`` means rejectioncountdb had no matching rows; numeric zero
    # means matching base records were present and their stored quantities
    # sum to zero (even if none joined to a configured reason name).
    if not rows and total_all is None:
        return Result.no_data("No rejection entries match that machine and period.",
                              source=SOURCE, window=(window.start, window.end))
    warnings: List[str] = []
    bad = [r for r in rows if r["rejected_count"] is None or r["rejected_count"] < 0]
    if bad:
        warnings.append(f"{len(bad)} entr(ies) have a missing or negative quantity and were "
                        "excluded from the reason totals.")
    good = [r for r in rows if r["rejected_count"] is not None and r["rejected_count"] >= 0]
    joined_sum = sum(int(r["rejected_count"]) for r in good)
    reasons: Dict[str, dict] = {}
    for r in good:
        d = reasons.setdefault(r["reason"], {"reason": r["reason"], "description": r["description"],
                                             "quantity": 0, "entries": 0})
        d["quantity"] += int(r["rejected_count"])
        d["entries"] += 1
    total = joined_sum
    unmatched = 0
    if total_all is not None:
        total = total_all
        unmatched = total_all - joined_sum
        if unmatched > 0:
            warnings.append(f"{unmatched} rejected part(s) belong to entries whose reason is not "
                            "defined in the rejection table; they are in the total but not in the "
                            "reason list.")
        elif unmatched < 0:
            warnings.append("Reason quantities exceed the period total (inconsistent source); the "
                            "total is reported as stored.")
    data = {
        "machine_id": machine_id, "total_rejected": total,
        "by_reason": sorted(reasons.values(), key=lambda x: (-x["quantity"], x["reason"])),
        "entries": len(good), "unmatched_reason_quantity": max(unmatched, 0),
        "filters": {"shift_id": shift_id, "program": program},
        "source_note": "Manual rejection entries only. ERP order-level rejection quantities are "
                       "reported separately and never added to this total.",
    }
    from .common import finish
    return finish(Result.success(data, source=SOURCE, warnings=warnings,
                                 window=(window.start, window.end)), prep, window)
