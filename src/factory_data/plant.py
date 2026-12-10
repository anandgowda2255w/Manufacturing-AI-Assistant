"""Plant-wide aggregation rules taken from the supplied FactoryDB source.

OEE - ``OEEController.GetShiftAverage`` (GET api/OEE/shiftwiseaverage)
--------------------------------------------------------------------
For every machine in the user's scope FactoryDB computes availability, performance and quality, turns any NaN/Infinity
into 0, clamps negatives to 0, and then takes the plain mean over ALL machine rows (``/ table.Rows.Count``) of:
OEE, availability, performance and quality.

A machine with nothing recorded (power-on time 0) therefore enters FactoryDB's mean as
availability 0 (0/0 -> NaN -> 0), performance 0 (SOP/0 -> NaN -> 0), quality 100 % (``partcounttotal == 0 ? 1``)
and OEE 0. MFGAI reproduces this for machines whose result is NO_DATA. Machines whose result FAILED (source
unavailable, error) have unknown values: they are left out of the mean and listed, never invented.
"""
from __future__ import annotations

from typing import Any, Dict

# What FactoryDB's arithmetic yields for a machine with no recorded activity (see module docstring).
NO_ACTIVITY_VALUES = {"oee_pct": 0.0, "availability_pct": 0.0, "performance_pct": 0.0, "quality_pct": 100.0}

RULE = ("mean over every machine of OEE, availability, performance and quality; a machine with no recorded "
        "activity counts as availability 0, performance 0, quality 100 and OEE 0 "
        "(FactoryDB OEEController shiftwiseaverage)")


def oee_shiftwise_average(machines: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Plant OEE from per-machine results ``{machine_id: Result.to_dict()}`` using FactoryDB's shiftwiseaverage rule."""
    included, no_data, failed = [], [], []
    rows = []
    for mid, r in sorted((machines or {}).items()):
        status = str(r.get("status") or "").upper()
        data = r.get("data") or {}
        # PARTIAL with a value = the machine's recorded part of the period (e.g. the current day still running);
        # FactoryDB's plant row uses the values recorded so far, so it is averaged in.
        if status in ("SUCCESS", "PARTIAL") and data.get("oee_pct") is not None:
            rows.append({k: float(data.get(k) or 0.0) for k in NO_ACTIVITY_VALUES})
            included.append(mid)
        elif status == "NO_DATA":
            rows.append(dict(NO_ACTIVITY_VALUES))
            no_data.append(mid)
        else:
            failed.append(mid)

    def mean(key):
        return round(sum(r[key] for r in rows) / len(rows), 2) if rows else None

    return {
        "average_oee_pct": mean("oee_pct"),
        "average_availability_pct": mean("availability_pct"),
        "average_performance_pct": mean("performance_pct"),
        "average_quality_pct": mean("quality_pct"),
        "rule": RULE,
        "machines_counted": len(rows),
        "machines_included": included,
        "machines_without_data_counted_as_no_activity": no_data,
        "machines_failed": failed,
        "complete": not failed and bool(included),
    }
