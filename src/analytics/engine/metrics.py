"""Shared by comparison and ranking: the per-machine metric table, coverage assessment and common-period values.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from factory_data.results import Result
from factory_data.window import TimeWindow
from analytics.engine._common import _minutes
from analytics.engine.rejections import _processed_count_denominator
import logging

_log = logging.getLogger(__name__)


# cross-machine metrics: compare and rank (computed from the FactoryDB service, deterministically)
# FactoryDB's own utilisation figures, all from the same OEE block (factory_data/oee.py): metric name -> result field.
UTILIZATION_METRICS = {"utilization": "utilisation_pct", "effective_utilization": "effective_utilisation_pct",
                       "capacity_utilization": "capacity_utilisation_pct"}
_OEE_FEATURE = {"availability", "performance", "quality", *UTILIZATION_METRICS}

_RANKING_METRICS = {*UTILIZATION_METRICS, "downtime", "production", "rejection", "rejection_rate", "availability",
                    "performance", "quality", "oee", "alarms", "setup"}


def _per_machine(res: Result, ids):
    """Normalise a service result (single machine -> Result, several -> fan-out dict) to
    {machine_id: (status, data, reason)}."""
    if res.data is not None and "machines" in res.data and len(ids) > 1:
        return {mid: (r["status"], r["data"], r["reason_code"]) for mid, r in res.data["machines"].items()}
    return {ids[0]: (res.status.value, res.data, res.reason_code)}


def _warm_machine_clocks(repo, ids):
    """Read every machine's newest and oldest history timestamp concurrently into the repository's own caches
    (``_last_closed_day`` / ``_first_record``: 10 minutes). prefetch_windows and prefetch_checks ask both for each
    machine before their concurrent part, one machine after another (measured 2026-11-12: ~4 s for 37 machines
    even when no day had to be evaluated). Same reads, same values; any failure leaves them to the normal path."""
    from factory_data.production_screen import _merge_memos, _parallel_workers, _worker_repo_factory
    make = _worker_repo_factory(repo)
    workers = min(_parallel_workers(), len(ids))
    if make is None or workers <= 1:
        return
    from concurrent.futures import ThreadPoolExecutor

    def run(batch):
        try:
            wr = make()
        except Exception:
            return None
        try:
            for mid in batch:
                for read in (wr._last_closed_day, wr._first_record):
                    try:
                        read(mid)
                    except Exception:
                        _log.warning("Warm-up read failed in a worker; the request reads it again", exc_info=True)
        finally:
            try:
                wr._inner._conn.close()
            except Exception:
                _log.debug("Closing a database connection failed", exc_info=True)
        return wr

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for wr in pool.map(run, [list(ids)[i::workers] for i in range(workers)]):
                if wr is not None:
                    _merge_memos(repo, wr)
    except Exception:
        _log.warning("Merging a worker's cached reads failed; they are read again", exc_info=True)


def _metric_table(svc, ids, w, needed):
    """{machine_id: {metric: value}} plus {machine_id: reason} for machines with no complete value."""
    values = {mid: {} for mid in ids}
    reasons = {}
    wants_rate = "rejection_rate" in needed
    if wants_rate:
        # rejected quantity / parts processed, both from the same FactoryDB services get_machine_rejection uses
        needed = tuple(m for m in needed if m != "rejection_rate") + ("rejection", "production")
    feats_needed = {"oee" if m in _OEE_FEATURE else m for m in needed}
    if len(ids) > 1 and hasattr(svc.repo, "prefetch_windows"):
        # One reference time for the whole comparison (every machine's running period ends at the same instant), so
        # the FactoryDB daily-view rows of all machines can be evaluated concurrently up front and then reused by the
        # unchanged per-machine calculations (same statements, same windows).
        from factory_data.service import ManufacturingService
        try:
            frozen = svc._now()
            svc = ManufacturingService(svc.repo, svc.live, now=lambda: frozen)
            pairs = []
            if "oee" in feats_needed and w.start < frozen:
                ow = TimeWindow(w.start, frozen) if w.end > frozen else w
                pairs += [(mid, ow) for mid in ids]
            if feats_needed & {"downtime", "production", "alarms", "setup"}:
                pairs += [(mid, w) for mid in ids]
            _warm_machine_clocks(svc.repo, ids)
            svc.repo.prefetch_windows(pairs)
            if hasattr(svc.repo, "prefetch_checks"):
                svc.repo.prefetch_checks(pairs)
        except Exception:
            _log.warning("Prefetch failed; falling back to reading each window separately", exc_info=True)
    calls = {
        "production": lambda: svc.production(ids, w, by_program=False),
        "oee": lambda: svc.oee(ids, w),
        "downtime": lambda: svc.downtime(ids, w),
        "rejection": lambda: svc.rejections(ids, w),
        "alarms": lambda: svc.alarm_history(ids, w),
        "setup": lambda: svc.setup_time(ids, w),
    }
    feats = set()
    for m in needed:
        feats.add("oee" if m in _OEE_FEATURE else m)
    for f in feats:
        for mid, (st, data, reason) in _per_machine(calls[f](), ids).items():
            # PARTIAL values are real FactoryDB values over the covered part of the period (e.g. a machine whose
            # history has gaps, or a period still in progress). They are kept and flagged; leaving them out made
            # HMC-2 disappear from "which machine has the highest downtime?".
            if st not in ("SUCCESS", "PARTIAL") or not data:
                reasons.setdefault(mid, f"{f}: {st} ({reason})")
                continue
            try:
                if f == "production":
                    if data.get("part_count") is None:
                        raise KeyError("part_count")
                    values[mid]["production"] = data["part_count"]
                    if wants_rate:
                        values[mid]["_rate_denominator_verified"] = _processed_count_denominator(st, data)[2]
                elif f == "downtime":
                    values[mid]["downtime"] = _minutes(data["total_downtime_seconds"])
                elif f == "rejection":
                    values[mid]["rejection"] = data["total_rejected"]
                elif f == "alarms":
                    values[mid]["alarms"] = data["alarm_count"]          # FactoryDB GetAlarmCount records
                elif f == "setup":
                    values[mid]["setup"] = _minutes(data["actual_setup_seconds"])
                else:
                    if data.get("oee_pct") is None:
                        raise KeyError("oee_pct")
                    values[mid].update(availability=data["availability_pct"], performance=data["performance_pct"],
                                       quality=data["quality_pct"], oee=data["oee_pct"])
                    for name, field in UTILIZATION_METRICS.items():      # same FactoryDB OEE block
                        if data.get(field) is not None:                  # not recorded stays absent, never zero
                            values[mid][name] = data[field]
            except (KeyError, TypeError):
                reasons.setdefault(mid, f"{f}: {st} ({reason or 'value not established'})")
                continue
            if st == "PARTIAL":
                values[mid].setdefault("_partial", {})[f] = reason or "PARTIAL"
    if "oee" in feats:
        # a multi-day OEE is FactoryDB's 'Average OEE' (plain mean of daily values), as in the single-machine answer
        from analytics.engine import daily_oee
        basis = daily_oee.apply_to_table(svc, values, w)
        if basis:
            for mid in ids:
                if values[mid].get("oee") is not None:
                    values[mid]["_oee_basis"] = basis
    if wants_rate:
        for mid in ids:
            v = values[mid]
            rejected, produced = v.get("rejection"), v.get("production")
            if rejected is None or produced is None:
                reasons.setdefault(mid, "rejection rate: rejected or produced quantity not established")
            elif not v.pop("_rate_denominator_verified", False):
                reasons[mid] = "rejection rate: the production count does not cover the whole period"
            elif produced <= 0:
                reasons[mid] = "rejection rate: no parts were produced"
            else:
                v["rejection_rate"] = round(rejected / produced * 100, 2)
                partial = v.get("_partial") or {}
                if "rejection" in partial or "production" in partial:
                    partial["rejection_rate"] = partial.get("rejection") or partial.get("production")
    return values, reasons


def _production_screen_rank_values(user_id, machine_ids, start_date, end_date):
    """Get ranking production values from the same FactoryDB screen adapter as summaries.

    Only machines with complete coverage for the requested production days
    are eligible for a definitive ranking. Failed, unsupported, or partial
    machines remain in the exclusion map; they are never assigned zero.
    """
    from factory_data.production_screen import calculate

    if not user_id:
        message = "An authenticated user is required to calculate authorized Production-screen ranking values."
        return {}, {mid: message for mid in machine_ids}, {
            "status": "error", "state": "UNAUTHORIZED", "message": message,
            "reason_code": "AUTHENTICATED_USER_REQUIRED",
        }

    result = calculate(user_id, machine_ids, start_date, end_date)
    data = result.get("data") or {}
    values, reasons = {}, dict(result.get("excluded_machines") or {})
    for machine in data.get("machines") or []:
        mid = machine.get("machine_id")
        coverage = machine.get("coverage") or {}
        total = machine.get("total_production")
        if total is None:
            reasons[mid] = "The Production-screen calculation returned no established production total."
            continue
        values[mid] = total
        if coverage.get("state") != "COMPLETE":
            # Production over the machine's recorded shifts only; callers flag it, gaps are not zero.
            partial_ids = result.setdefault("_partial_production", set())
            partial_ids.add(mid)

    for mid in machine_ids:
        if mid not in values and mid not in reasons:
            reasons[mid] = result.get("message") or "Production-screen data was unavailable."
    return values, reasons, result


# PARTIAL reasons that only describe WHICH part of the period has records (or that the period is still running).
# For comparisons they are superseded by the explicit coverage assessment (analytics/coverage.py), which checks
# every machine's recorded span and gaps; any other PARTIAL reason still prevents a definitive winner.
_COVERAGE_ONLY_REASONS = {"HISTORICAL_DATES_WITHOUT_RECORDS", "PERIOD_IN_PROGRESS", "FRESHNESS_UNDETERMINED",
                          "DATA_STALE", "PRODUCTION_SCREEN_COVERAGE_INCOMPLETE", "PARTIAL"}


def _non_coverage_partial(values, mid, feature) -> bool:
    reason = (values.get(mid, {}).get("_partial") or {}).get(feature)
    return bool(reason) and reason not in _COVERAGE_ONLY_REASONS


def _rank_rows(rows, order):
    """Deterministic order: value, ties broken by machine id."""
    return sorted(rows, key=lambda r: (-r["value"] if order == "desc" else r["value"], r["machine_id"]))


class _PrefetchedBounds:
    """The repository with ``history_bounds_in_window`` answered from bounds already read for this window; every
    other attribute (and any window or machine not prefetched) is the repository's own."""

    def __init__(self, repo, w, bounds):
        self._repo, self._w, self._bounds = repo, w, bounds

    def history_bounds_in_window(self, mid, w):
        if w == self._w and mid in self._bounds:
            return self._bounds[mid]
        return self._repo.history_bounds_in_window(mid, w)

    def __getattr__(self, name):
        return getattr(self._repo, name)


def _coverage_prefetched(svc, ids, w):
    """``svc`` for coverage.assess with each machine's reads done concurrently up front: its in-window bounds and
    the recorded-days probe of its gaps (the memoized history_days_with_rows, handed back to the repository's memo).
    coverage.assess then asks exactly these, machine after machine, and gets the same answers without waiting on
    FactoryDB (measured 2026-11-12: ~3.5 s for 37 machines one after another). Any failure leaves that read to
    assess itself."""
    from types import SimpleNamespace
    from analytics import coverage as cov_mod
    from factory_data.production_screen import _merge_memos, _parallel_workers, _worker_repo_factory
    repo = svc.repo
    make = _worker_repo_factory(repo)
    workers = min(_parallel_workers(), len(ids))
    if make is None or workers <= 1 or not hasattr(repo, "history_bounds_in_window"):
        return svc
    from concurrent.futures import ThreadPoolExecutor
    bounds = {}

    def run(batch):
        try:
            wr = make()
        except Exception:
            return None
        try:
            for mid in batch:
                try:
                    b = wr.history_bounds_in_window(mid, w)
                except Exception:
                    continue
                bounds[mid] = b
                if b:
                    try:
                        cov_mod._gap_days(wr, mid, b["min"], b["max"])
                    except Exception:
                        _log.warning("Coverage gap check failed in a worker; the request checks it again", exc_info=True)
        finally:
            try:
                wr._inner._conn.close()
            except Exception:
                _log.debug("Closing a database connection failed", exc_info=True)
        return wr

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for wr in pool.map(run, [list(ids)[i::workers] for i in range(workers)]):
                if wr is not None:
                    _merge_memos(repo, wr)
    except Exception:
        return svc
    return SimpleNamespace(repo=_PrefetchedBounds(repo, w, bounds), _now=getattr(svc, "_now", None),
                           live=getattr(svc, "live", None))


def _comparison_coverage(svc, metric_features, ids, w, production_result, names):
    """Coverage assessment for a comparison/ranking (see analytics/coverage.py), or None when it cannot be read.

    Returns {"assessment": public coverage dict, "comparable": bool, "scenario": str,
             "production_shared": shared-shift production (when production is compared), "common_tw": TimeWindow|None}.
    """
    from analytics import coverage as cov_mod
    if not ids or not cov_mod.can_assess(svc.repo):
        return None
    try:
        cov = cov_mod.assess(_coverage_prefetched(svc, ids, w), ids, w, names=names)
    except Exception:
        return None
    info = {"assessment": cov_mod.public(cov), "scenario": cov["scenario"], "comparable": cov["comparable"],
            "common_tw": cov_mod.common_window(cov)}
    if "production" in metric_features and production_result:
        machines = (production_result.get("data") or {}).get("machines") or []
        with_values = [m.get("machine_id") for m in machines if m.get("total_production") is not None]
        shared = cov_mod.shared_shift_production(machines, with_values)
        per_machine = {m["machine_id"]: (m.get("coverage") or {}).get("covered_shifts") for m in machines}
        # production is like-for-like only when every machine was counted over exactly the same shift occurrences
        shared["identical_shifts"] = bool(with_values) and len(with_values) >= 2 and all(
            per_machine.get(mid) == shared["shift_count"] for mid in with_values)
        info["production_shared"] = shared
    return info


def _effective_scenario(cov_info, comparable, n_machines):
    if n_machines <= 1:
        return cov_info["scenario"]
    if comparable:
        return "A"
    # the metric-level evidence (e.g. shift-level production gaps) is finer than the day-level coverage check
    return "B" if cov_info["scenario"] == "A" else cov_info["scenario"]


def _common_period_ranking(svc, metric, feature, order, ranked, cov_info, names):
    """Scenario C: the same metric over the common reporting period (never replaces the requested period).

    Production: the shift occurrences in which every ranked machine has records (Production-screen per-shift
    results, no extra query). Other metrics: recalculated with the same FactoryDB services over the common
    recorded window for the machines without day gaps inside it.
    """
    scenario = _effective_scenario(cov_info, False, len(ranked))
    if len(ranked) < 2 or scenario not in ("B", "C"):
        return None
    if metric == "production":
        shared = cov_info.get("production_shared") or {}
        if not shared.get("shift_count"):
            return {"available": False, "basis": "shared_shifts",
                    "reason": "No configured shift occurrence has records for every compared machine."}
        rows = [{"machine_id": mid, "machine_name": names.get(mid, mid), "metric": metric, "value": v}
                for mid, v in shared["values"].items()]
        first, last = shared.get("first"), shared.get("last")
        out = {"available": True, "basis": "shared_shifts", "shift_count": shared["shift_count"],
               "first_shift": {"date": first[0], "shift_id": first[1]} if first else None,
               "last_shift": {"date": last[0], "shift_id": last[1]} if last else None,
               "ranking": _rank_rows(rows, order), "comparable": True}
        out["top"] = out["ranking"][0]
        return out
    tw = cov_info.get("common_tw")
    if scenario != "C" or tw is None:
        return None
    eligible = cov_info["assessment"].get("common_eligible") or []
    if len(eligible) < 2:
        return {"available": False, "basis": "common_window",
                "start": cov_info["assessment"]["common_window"]["start"],
                "end": cov_info["assessment"]["common_window"]["end"],
                "reason": "Fewer than two machines have records for every day of the common period."}
    values, reasons = _metric_table(svc, eligible, tw, (metric,))
    rows = [{"machine_id": mid, "machine_name": names.get(mid, mid), "metric": metric, "value": values[mid][metric]}
            for mid in eligible if metric in values.get(mid, {})]
    out = {"available": bool(rows), "basis": "common_window",
           "start": cov_info["assessment"]["common_window"]["start"],
           "end": cov_info["assessment"]["common_window"]["end"],
           "ranking": _rank_rows(rows, order),
           "not_eligible": sorted(set(r["machine_id"] for r in ranked) - set(eligible)),
           "comparable": bool(rows) and cov_info["assessment"].get("common_comparable")
           and len(rows) == len(eligible) and not any(_non_coverage_partial(values, r["machine_id"], feature)
                                                      for r in rows)}
    if out["comparable"]:
        out["top"] = out["ranking"][0]
    return out


def _common_period_comparison(svc, data, cov_info, comparable, names):
    """Scenario B/C for a multi-metric comparison: values over the common reporting period (see
    _common_period_ranking for the bases). Returns None when not applicable."""
    if comparable or len(data) < 2:
        return None
    scenario = _effective_scenario(cov_info, False, len(data))
    out = {"scenario": scenario, "production": None, "metrics": None}
    shared = cov_info.get("production_shared") or {}
    if shared.get("shift_count"):
        first, last = shared.get("first"), shared.get("last")
        out["production"] = {"basis": "shared_shifts", "shift_count": shared["shift_count"],
                             "first_shift": {"date": first[0], "shift_id": first[1]} if first else None,
                             "last_shift": {"date": last[0], "shift_id": last[1]} if last else None,
                             "values": shared["values"]}
    tw = cov_info.get("common_tw")
    eligible = cov_info["assessment"].get("common_eligible") or []
    if scenario == "C" and tw is not None and len(eligible) >= 2:
        values, reasons = _metric_table(svc, eligible, tw, ("downtime", "rejection", "oee"))
        keys = ("downtime", "rejection", "availability", "performance", "quality", "oee")
        out["metrics"] = {"basis": "common_window",
                          "start": cov_info["assessment"]["common_window"]["start"],
                          "end": cov_info["assessment"]["common_window"]["end"],
                          "rows": [{"machine_id": mid, "machine_name": names.get(mid, mid),
                                    **{k: values.get(mid, {}).get(k) for k in keys}} for mid in eligible],
                          "not_eligible": sorted(set(r["machine_id"] for r in data) - set(eligible))}
    return out if (out["production"] or out["metrics"]) else None
