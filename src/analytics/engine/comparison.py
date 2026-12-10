"""Machine comparison (compare_machine_analytics).

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from factory_data.results import Result
from analytics.engine._common import _canonical_ids, _err, _from_result, _guard, _period, get_service
from analytics.engine.metrics import (
    _common_period_comparison, _comparison_coverage, _effective_scenario, _metric_table,
    _non_coverage_partial, _production_screen_rank_values,
)


@_guard
def compare_machine_analytics(machine_ids=None, start_date=None, end_date=None, user_id=None):
    if not user_id:
        message = "An authenticated user is required to compare authorized machine analytics."
        return _err(message, state="UNAUTHORIZED", reason_code="AUTHENTICATED_USER_REQUIRED")
    if not start_date or not end_date:
        return {"status": "error", "message": "start_date and end_date are required.", "data": []}
    svc = get_service()
    ids, unknown = _canonical_ids(svc, machine_ids)
    if not ids:
        return {"status": "error", "message": "No machines available to compare.", "data": []}
    if len(ids) < 2:
        return {"status": "error", "data": [],
                "message": "Please specify at least two machines to compare, or ask to compare all machines."}
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    # Establish production-screen authorization before any manufacturing
    # metric query is run. Every requested machine is checked by the source
    # adapter before the other comparison metrics are read.
    production_values, production_reasons, production_result = _production_screen_rank_values(
        user_id, ids, start_date, end_date)
    if production_result.get("state") == "UNAUTHORIZED":
        return _err(production_result["message"], state="UNAUTHORIZED",
                    reason_code=production_result.get("reason_code", "MACHINE_ACCESS_DENIED"))
    if production_result.get("state") in {"ERROR", "UNAVAILABLE", "TIMEOUT", "DATABASE_ERROR"} and not production_values:
        # Production unavailable must not erase the other compared metrics: every machine's
        # production is reported unavailable with this reason instead.
        production_reasons = {mid: production_reasons.get(mid) or production_result.get("message")
                              or "Production-screen data could not be read." for mid in ids}
    # Production comparison values use the same Production-screen adapter as
    # production summaries. Other columns retain their established FactoryDB
    # reporting/OEE services.
    values, reasons = _metric_table(svc, ids, w, ("downtime", "rejection", "oee"))
    for mid in ids:
        if mid in production_values:
            values[mid]["production"] = production_values[mid]
            if mid in (production_result.get("_partial_production") or ()):
                values[mid].setdefault("_partial", {})["production"] = "PRODUCTION_SCREEN_COVERAGE_INCOMPLETE"
        elif mid in production_reasons:
            reasons[mid] = f"production: {production_reasons[mid]}"
    # A machine stays in the comparison with every metric that could be established; a missing metric is
    # None with its reason (never zero). Previously one missing metric (e.g. no rejection entries) removed
    # the machine, so "compare downtime of HMC-2 and NOVA-02" returned NO_DATA.
    keys = ("production", "downtime", "rejection", "availability", "performance", "quality", "oee")
    data, excluded, missing_metrics = [], {}, {}
    for mid in ids:                     # utilization comes with the OEE values; None (not zero) when not recorded
        if "oee" in values[mid]:
            values[mid].setdefault("utilization", None)
    for mid in ids:
        v = values[mid]
        if not any(k in v for k in keys):
            excluded[mid] = reasons.get(mid, "no data")
            continue
        row = {"machine_id": mid, **{k: v.get(k) for k in keys}, "utilization": v.get("utilization")}
        if v.get("_partial"):
            row["partial_coverage"] = sorted(v["_partial"])
        absent = [k for k in keys if k not in v]
        if absent:
            missing_metrics[mid] = {"metrics": absent, "reason": reasons.get(mid, "not established")}
            row["unavailable_metrics"] = absent
        data.append(row)
    for u in unknown:
        excluded[u] = "not configured in FactoryDB"
    if not data:
        return _err("No data was found for the requested machines in this period.",
                    state="NO_DATA", reason_code="NO_MATCHING_RECORDS", data={"excluded_machines": excluded})
    names = {m.machine_id: m.machine_name for m in svc.repo.list_machines()}
    for row in data:
        row["machine_name"] = names.get(row["machine_id"], row["machine_id"])
    # Coverage-aware comparison (scenarios A-E): the requested period is never changed; when the machines recorded
    # different parts of it, the same metrics are additionally calculated over their common reporting period.
    cov_info = _comparison_coverage(svc, {"production", "oee", "downtime", "rejection"},
                                    [r["machine_id"] for r in data], w, production_result, names)
    common_out = None
    if cov_info is not None:
        comparable = cov_info["comparable"] and (
            len(data) < 2 or bool((cov_info.get("production_shared") or {}).get("identical_shifts"))
            or all(r.get("production") is None for r in data))
        for row in data:
            row["coverage"] = cov_info["assessment"]["machines"].get(row["machine_id"])
            flagged = row.get("partial_coverage") or []
            if comparable and flagged:
                keep = [f for f in flagged if _non_coverage_partial(values, row["machine_id"], f)]
                if keep:
                    row["partial_coverage"] = keep
                else:
                    row.pop("partial_coverage", None)
            elif not comparable and len(data) > 1 and not flagged:
                row["partial_coverage"] = ["coverage"]
        common_out = _common_period_comparison(svc, data, cov_info, comparable, names)
    complete = not excluded and not missing_metrics and not any(r.get("partial_coverage") for r in data)
    out = {"status": "success" if complete else "partial",
           "state": "SUCCESS" if complete else "PARTIAL", "data": data,
           "message": "" if complete else "The comparison is incomplete; one or more machines lack complete evidence."}
    out["calculation_method"] = "production_screen"
    if cov_info is not None:
        out["coverage"] = {k: v for k, v in cov_info["assessment"].items() if k != "machines"}
        out["coverage"]["scenario"] = _effective_scenario(cov_info, comparable, len(data))
    if common_out:
        out["common_period"] = common_out
    out["warnings"] = []
    from analytics.engine import daily_oee
    basis = daily_oee.basis_of(values)
    if basis:
        out["oee_basis"] = basis
        out["warnings"].append(daily_oee.basis_note(basis, w, svc))
    if excluded:
        out["excluded_machines"] = excluded
        out["warnings"].append("Machines without any data were left out: " + ", ".join(sorted(excluded)) + ".")
    if missing_metrics:
        out["missing_metrics"] = missing_metrics
        out["warnings"] += [f"{mid}: {', '.join(m['metrics'])} unavailable ({m['reason']}); shown as unavailable, "
                            "not zero." for mid, m in missing_metrics.items()]
    return out
