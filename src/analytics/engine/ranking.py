"""Machine ranking by one metric (rank_machines_by_metric).

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from factory_data.results import Result
from analytics.engine._common import _canonical_ids, _err, _from_result, _guard, _period, get_service
from analytics.engine.metrics import (
    _OEE_FEATURE, _RANKING_METRICS, _common_period_ranking, _comparison_coverage, _effective_scenario,
    _metric_table, _non_coverage_partial, _production_screen_rank_values, _rank_rows,
)


@_guard
def rank_machines_by_metric(metric, order="desc", start_date=None, end_date=None, limit=None,
                            machine_ids=None, rank_requests=None, user_id=None):
    """Rank machines by one metric. ``machine_ids`` (even an empty list) scopes the candidate pool (contextual
    follow-ups and authorization); None means every enabled FactoryDB machine. Sorting and rank positions are
    computed here, never by the LLM. Machines without a complete value are excluded and listed."""
    metric = (metric or "").strip().lower()
    if metric not in _RANKING_METRICS:
        return {"status": "error", "message": f"Unsupported ranking metric: {metric}"}
    if not user_id:
        message = "An authenticated user is required to rank authorized machine analytics."
        return _err(message, state="UNAUTHORIZED", reason_code="AUTHENTICATED_USER_REQUIRED")
    order = "asc" if (order or "").strip().lower() == "asc" else "desc"
    svc = get_service()
    if machine_ids is not None:
        ids, unknown = _canonical_ids(svc, sorted({str(m).upper() for m in machine_ids if m}))
        if not ids and not unknown:
            return {"status": "error", "message": "No authorized machines available to rank"}
        scope_ids = sorted(ids)
    else:
        ids, unknown = _canonical_ids(svc, None)[0], []
        scope_ids = []
    if not ids:
        return {"status": "error", "message": f"No data found to rank machines by {metric} for the specified machines"}
    w = _period(svc, start_date, end_date)
    if isinstance(w, Result):
        return _from_result(w)
    production_result = None
    if metric == "production":
        production_values, reasons, production_result = _production_screen_rank_values(
            user_id, ids, start_date, end_date)
        if production_result.get("state") == "UNAUTHORIZED":
            return _err(production_result["message"], state="UNAUTHORIZED",
                        reason_code=production_result.get("reason_code", "MACHINE_ACCESS_DENIED"))
        if production_result.get("state") in {"ERROR", "UNAVAILABLE", "TIMEOUT", "DATABASE_ERROR"} and not production_values:
            return _err(production_result.get("message") or "Production-screen data could not be read.",
                        state=production_result.get("state", "ERROR"),
                        reason_code=production_result.get("reason_code", "PRODUCTION_SCREEN_FAILED"),
                        data={"excluded_machines": reasons})
        values = {mid: {"production": value} for mid, value in production_values.items()}
        for mid in production_result.get("_partial_production") or ():
            if mid in values:
                values[mid]["_partial"] = {"production": "PRODUCTION_SCREEN_COVERAGE_INCOMPLETE"}
    else:
        values, reasons = _metric_table(svc, ids, w, (metric,))
    names = {m.machine_id: m.machine_name for m in svc.repo.list_machines()}
    feature = "oee" if metric in _OEE_FEATURE else metric
    ranked = [{"machine_id": mid, "machine_name": names.get(mid, mid), "metric": metric,
               "value": values.get(mid, {})[metric],
               "partial_coverage": feature in (values.get(mid, {}).get("_partial") or {})}
              for mid in ids if metric in values.get(mid, {})]
    excluded = {mid: reasons.get(mid, "incomplete data") for mid in ids
                if metric not in values.get(mid, {})}
    for u in unknown:
        excluded[u] = "not configured in FactoryDB"
    if not ranked:
        msg = (f"No data found to rank machines by {metric} for the specified machines" if machine_ids is not None
               else f"No data found to rank machines by {metric}")
        failed_state = (production_result or {}).get("state")
        if not failed_state:
            # A range that cannot be evaluated is UNAVAILABLE, not "no data".
            failed_state = ("UNAVAILABLE" if any("UNAVAILABLE" in str(r) or "DAILY_VIEWS" in str(r)
                                                 for r in excluded.values()) else "NO_DATA")
            if failed_state == "UNAVAILABLE":
                msg = (f"Machines cannot be ranked by {metric} for this period: " +
                       next(str(r) for r in excluded.values() if "UNAVAILABLE" in str(r) or "DAILY_VIEWS" in str(r)))
            elif metric == "rejection_rate" and any("production count does not cover" in str(r)
                                                    for r in excluded.values()):
                msg = (f"No machine's production count covers the whole period {start_date} to {end_date} (there are "
                       "days without counter readings), so a rejection rate cannot be worked out for it. Ask for a "
                       "shorter period, for example last month, or rank by the number of rejected parts instead.")
        return {"status": "error", "state": failed_state, "message": msg,
                "reason_code": (production_result or {}).get("reason_code", "NO_MATCHING_RECORDS"),
                "excluded_machines": excluded}

    _sorted = _rank_rows

    ranked = _sorted(ranked, order)
    # Coverage-aware eligibility (scenarios A-E, analytics/coverage.py): which ranked machines recorded comparable
    # parts of the period. Coverage-only PARTIAL flags (gaps, period still running) are then judged by it instead.
    cov_info = _comparison_coverage(svc, {feature}, [r["machine_id"] for r in ranked], w, production_result, names)
    if cov_info is not None:
        comparable = cov_info["comparable"]
        if metric == "production":
            comparable = bool(cov_info.get("production_shared", {}).get("identical_shifts")) or len(ranked) == 1 and \
                not ranked[0]["partial_coverage"]
        for r in ranked:
            r["coverage"] = cov_info["assessment"]["machines"].get(r["machine_id"])
            if comparable and not _non_coverage_partial(values, r["machine_id"], feature):
                r["partial_coverage"] = False
    requested_limit, display = None, ranked
    if limit:
        try:
            requested_limit = int(limit)
            if requested_limit > 0:
                display = ranked[:requested_limit]
        except (TypeError, ValueError):
            requested_limit = None
    # Machines with no recorded history at all in the period cannot be ranked; they are listed, but they do not
    # make the ranking of the machines that do have complete values indefinite. Any other exclusion does.
    no_history = {mid for mid, r in excluded.items() if "NO_DATA" in str(r) or "NO_MATCHING_RECORDS" in str(r)
                  or "NO_ROWS" in str(r)}
    # The ranking covers every machine with an established value; machines without one are listed with their
    # reason (never ranked as zero). One machine without a value (e.g. VC-9: no counter readings) no longer makes
    # the ranking of the others "not established".
    other_excluded = {mid: r for mid, r in excluded.items() if mid not in no_history}
    # A machine whose value covers only part of the period is shown (marked) but cannot be declared the definitive
    # winner: the ranking is then PARTIAL with every value listed, instead of hiding that machine.
    any_partial = any(r.get("partial_coverage") for r in ranked)
    if cov_info is not None and not comparable and len(ranked) > 1:
        any_partial = True
    coverage_complete = bool(ranked) and not any_partial
    result = {"metric": metric, "order": order, "start_date": str(start_date), "end_date": str(end_date),
              "requested_limit": requested_limit, "ranking": display,
              "scope": "subset" if scope_ids else "plant", "scope_machine_ids": scope_ids,
              "coverage_complete": coverage_complete}
    if coverage_complete:
        result["top"] = display[0]
    if cov_info is not None:
        result["coverage"] = {k: v for k, v in cov_info["assessment"].items() if k != "machines"}
        result["coverage"]["scenario"] = _effective_scenario(cov_info, comparable, len(ranked))
        common = _common_period_ranking(svc, metric, feature, order, ranked, cov_info, names)
        if common:
            result["common_period"] = common
    if metric == "production":
        result["calculation_method"] = "production_screen"
        result["calculation_method_label"] = "FactoryDB Production screen"
    if excluded:
        result["excluded_machines"] = excluded
    if other_excluded and ranked:
        names_x = [f"{names.get(m, m)} ({str(r)[:90]})" for m, r in sorted(other_excluded.items())]
        result["excluded_note"] = ("Not ranked (no established value; not counted as zero): " + "; ".join(names_x[:8])
                                   + (f"; and {len(names_x) - 8} more" if len(names_x) > 8 else "") + ".")
    if metric in ("oee", "availability", "performance", "quality"):
        from analytics.engine import daily_oee
        basis = daily_oee.basis_of(values)
        if basis:
            result["oee_basis"] = basis
            result["metric_note"] = daily_oee.basis_note(basis, w, svc)
    if metric == "rejection":
        result["metric_note"] = ("Ranked by the number of rejected parts entered in FactoryDB. A machine that makes more "
                                 "parts usually has more rejects, so ask for the rejection rate to compare machines "
                                 "by the share of their parts that were rejected.")
    if metric == "rejection_rate":
        result["metric_note"] = ("Rejection rate = rejected parts entered in FactoryDB / parts produced (FactoryDB counter), "
                                 "for each machine over the same period. Machines whose production count does not "
                                 "cover the whole period are listed, not ranked.")
    partial_ids = [r["machine_id"] for r in ranked if r.get("partial_coverage")]
    if partial_ids:
        result["partial_coverage_machines"] = partial_ids
        result["partial_coverage_note"] = (
            f"{len(partial_ids)} ranked machine(s) have values over their recorded data only (gaps in the period "
            "are not counted as zero): " + ", ".join(names.get(m, m) for m in partial_ids) + ".")
    if no_history:
        result["machines_without_history"] = sorted(no_history)
        result["ranking_scope_note"] = (f"Ranked among the {len(ranked)} machine(s) with recorded data; "
                                        f"{len(no_history)} configured machine(s) have no recorded data in this "
                                        "period and are not ranked (not treated as zero).")
    if rank_requests and coverage_complete:
        entries = []
        for req in rank_requests:
            if isinstance(req, (int, str)) and str(req).strip().isdigit():
                # The live Router (Groq gpt-oss-20b) emits bare positions, e.g. [2] for "second-highest":
                # position N in this request's own order.
                req = {"order": order, "position": int(str(req).strip())}
            req_order = "asc" if str((req or {}).get("order", "desc")).strip().lower() == "asc" else "desc"
            try:
                position = max(1, int((req or {}).get("position") or 1))
            except (TypeError, ValueError):
                position = 1
            ordered = _sorted(ranked, req_order)
            if position - 1 < len(ordered):
                entries.append({"order": req_order, "position": position, **ordered[position - 1]})
            else:
                entries.append({"order": req_order, "position": position,
                                "error": f"Only {len(ordered)} machine(s) available to rank"})
        result["rank_requests"] = entries
    out = {"status": "success" if coverage_complete else "partial",
           "state": "SUCCESS" if coverage_complete else "PARTIAL", "data": result,
           "message": "" if coverage_complete else
           "The ranking is incomplete; no overall highest or lowest machine can be established."}
    if excluded:
        out["warnings"] = ["Machines without a complete value were left out of the ranking: "
                           + ", ".join(sorted(excluded)) + "."]
    return out
