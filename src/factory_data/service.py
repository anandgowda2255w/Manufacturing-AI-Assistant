"""Cross-feature facade (P2 Day 7).

One entry point per feature, with consistent period and machine filtering and the
same structured result everywhere. P3 wraps this in authenticated API endpoints and
P4 registers it as chatbot tools; neither needs to change the calculations.

Filtering rules
---------------
* Machines must be named explicitly (a list) or requested with ``all_machines=True``.
  Nothing is carried over from an earlier request (master rule 10).
* A period is a :class:`TimeWindow` or a whole production day. The production day
  starts at the first enabled shift's start (verified FactoryDB rule).
* Per-machine results are never merged into a plant figure unless every requested
  machine succeeded; otherwise the plant figure is reported as incomplete.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import contextlib
import functools
from typing import Callable, Dict, List, Optional, Sequence

from . import alarms, downtime, machine_status, oee, orders, plant, production, rejections, setup_time, shifts
from .live_provider import LiveStatusProvider, UnavailableLiveStatusProvider
from .results import DataClass, Result, Status
from .errors import describe_error, error_code
from .window import TimeWindow


def _snapshotted(fn):
    """Run a public calculation inside ONE settings snapshot (U-14): configuration changed in FactoryDB while it runs
    applies to the next calculation. Repositories without snapshots (test doubles) are unaffected."""
    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        ctx = getattr(self.repo, "snapshot", None)
        with (ctx() if ctx else contextlib.nullcontext()):
            return fn(self, *a, **kw)
    return wrapper


class ManufacturingService:
    def __init__(self, repo, live_provider: Optional[LiveStatusProvider] = None,
                 now: Optional[Callable[[], datetime]] = None):
        self.repo = repo
        self.live = live_provider or UnavailableLiveStatusProvider()
        # default reference time: the database server's clock when the repository offers it (U-20)
        self._now = now or getattr(repo, "server_now", datetime.now)

    # -- period / machine resolution ------------------------------------------
    @_snapshotted
    def production_day(self, day: date) -> Result:
        r = shifts.get_shift_windows(self.repo, day)
        if r.status != Status.SUCCESS:
            return r
        start = r.windows[0].start
        return Result.success({"start": start, "end": start + timedelta(days=1)},
                              source=shifts.SOURCE, warnings=r.warnings)

    def resolve_machines(self, machine_ids: Optional[Sequence[str]], all_machines: bool = False) -> Result:
        try:
            if all_machines:
                ids = [m.machine_id for m in self.repo.list_machines()]
                if not ids:
                    return Result.no_data("No machines are configured in FactoryDB.",
                                          source="factory:devicesettings")
                warn = []
                excl = getattr(self.repo, "excluded_enabled_machines", None)
                dropped = excl() if excl else []
                if dropped:
                    warn.append("Enabled machine(s) excluded from all-machine results because FactoryDB's reports "
                                "require a group, category, in-charge and brand record: " + ", ".join(dropped) + ".")
                return Result.success({"machine_ids": ids}, warnings=warn)
            ids = list(dict.fromkeys(str(x).strip() for x in (machine_ids or []) if str(x).strip()))
        except Exception as exc:
            return Result.error(f"Machines could not be listed: {describe_error(exc)}",
                                reason_code=error_code(exc), source="factory:devicesettings")
        if not ids:
            return Result.invalid("Name at least one machine (or ask for all machines explicitly).",
                                  reason_code="MACHINE_REQUIRED")
        return Result.success({"machine_ids": ids})

    # -- generic per-machine fan-out -------------------------------------------
    def _fan_out(self, fn: Callable[[str], Result], machine_ids, all_machines, aggregate=None,
                 always_group: bool = False) -> Result:
        sel = self.resolve_machines(machine_ids, all_machines)
        if sel.status != Status.SUCCESS:
            return sel
        ids = sel.data["machine_ids"]
        results = {mid: fn(mid) for mid in ids}
        if len(ids) == 1 and not always_group:
            return results[ids[0]]
        states = {r.status for r in results.values()}
        data = {"machines": {mid: r.to_dict() for mid, r in results.items()},
                "status_by_machine": {mid: r.status.value for mid, r in results.items()}}
        warnings: List[str] = list(sel.warnings)
        complete = states == {Status.SUCCESS}
        if aggregate:
            data["plant"] = aggregate({k: v for k, v in results.items() if v.status == Status.SUCCESS},
                                      complete)
            if not complete:
                warnings.append("The plant figure covers only the machines that succeeded.")
        win = next((r for r in results.values() if r.window_start), None)
        kw = {"window": (win.window_start, win.window_end)} if win else {}
        if complete:
            return Result.success(data, source="factory", warnings=warnings, **kw)
        if states <= {Status.NO_DATA}:
            return Result(Status.NO_DATA, data, "No data for any requested machine.",
                          "NO_MATCHING_RECORDS", warnings, DataClass.HISTORICAL, True,
                          "factory", *(kw.get("window") or (None, None)))
        if states <= {Status.INVALID_INPUT}:
            return Result.invalid("None of the requested machines could be used.",
                                  reason_code="NO_VALID_MACHINE")
        return Result.partial(data, "MACHINE_RESULTS_MIXED",
                              "Not every machine returned a complete result.", source="factory",
                              warnings=warnings, data_class=DataClass.HISTORICAL, **kw)

    # -- features ---------------------------------------------------------------
    @_snapshotted
    def machine_status(self, machine_id: str, *, mode: str = "current", at: Optional[datetime] = None,
                       window: Optional[TimeWindow] = None) -> Result:
        if mode == "current":
            return machine_status.get_current_machine_status(self.repo, self.live, machine_id)
        if mode == "historical":
            if at is not None:
                return machine_status.get_historical_machine_status(self.repo, machine_id, at)
            if window is not None:
                return machine_status.get_status_breakdown(self.repo, machine_id, window)
            return Result.invalid("A historical status query needs a time or a period.",
                                  reason_code="TIME_REQUIRED")
        return Result.invalid("mode must be 'current' or 'historical'.", reason_code="INVALID_MODE")

    @_snapshotted
    def production(self, machine_ids, window: TimeWindow, *, all_machines=False, by_program=True,
                   always_group=False) -> Result:
        def agg(ok, complete):
            return {"total_part_count": sum(r.data["part_count"] for r in ok.values()),
                    "complete": complete, "machines_included": sorted(ok)}
        return self._fan_out(lambda m: production.get_production(self.repo, m, window, by_program=by_program),
                             machine_ids, all_machines, agg, always_group)

    @_snapshotted
    def oee(self, machine_ids, window: TimeWindow, *, all_machines=False, always_group=False) -> Result:
        res = self._fan_out(lambda m: oee.get_oee(self.repo, m, window, now=self._now),
                            machine_ids, all_machines, None, always_group)
        if isinstance(res.data, dict) and "machines" in res.data:
            # FactoryDB OEEController shiftwiseaverage: mean over every machine, no-activity machines count as 0
            res.data["plant"] = plant.oee_shiftwise_average(res.data["machines"])
            failed = res.data["plant"]["machines_failed"]
            if failed:
                res.warnings.append("The plant figure leaves out machine(s) whose OEE could not be read: "
                                    + ", ".join(failed) + ".")
        return res

    @_snapshotted
    def utilisation(self, machine_ids, window: TimeWindow, *, all_machines=False) -> Result:
        return self._fan_out(lambda m: oee.get_utilisation(self.repo, m, window, now=self._now),
                             machine_ids, all_machines)

    @_snapshotted
    def downtime(self, machine_ids, window: TimeWindow, *, all_machines=False, always_group=False) -> Result:
        def agg(ok, complete):
            return {"total_downtime_seconds": sum(r.data["total_downtime_seconds"] for r in ok.values()),
                    "complete": complete, "machines_included": sorted(ok)}
        return self._fan_out(lambda m: downtime.get_downtime(self.repo, m, window),
                             machine_ids, all_machines, agg, always_group)

    @_snapshotted
    def shift_comparison(self, machine_id: str, day: date, **kw) -> Result:
        return shifts.compare_shifts(self.repo, machine_id, day, now=self._now, **kw)

    @_snapshotted
    def setup_time(self, machine_ids, window: TimeWindow, *, order=None, all_machines=False) -> Result:
        return self._fan_out(lambda m: setup_time.get_setup_time(self.repo, m, window, order=order),
                             machine_ids, all_machines)

    @_snapshotted
    def alarm_history(self, machine_ids, window: TimeWindow, *, include_ignored=False,
                      all_machines=False) -> Result:
        return self._fan_out(lambda m: alarms.get_alarm_history(self.repo, m, window,
                                                                include_ignored=include_ignored),
                             machine_ids, all_machines)

    @_snapshotted
    def rejections(self, machine_ids, window: TimeWindow, *, all_machines=False, always_group=False, **kw) -> Result:
        def agg(ok, complete):
            return {"total_rejected": sum(r.data["total_rejected"] for r in ok.values()),
                    "complete": complete, "machines_included": sorted(ok)}
        return self._fan_out(lambda m: rejections.get_rejections(self.repo, m, window, **kw),
                             machine_ids, all_machines, agg, always_group)

    @_snapshotted
    def production_orders(self, **kw) -> Result:
        return orders.get_order_progress(self.repo, **kw)

    @_snapshotted
    def production_output(self, **kw) -> Result:
        return orders.get_production_output(self.repo, **kw)
