"""One evaluation of FactoryDB's daily view per request, shared by every view-based metric.

Problem (measured on the FactoryDB server, HMC-2): an OEE request called seven view-based repository
methods (time/part count, status 13, status 12, downtime by code, setup code 2, load/unload code 3,
SOP rows). Each one re-ran FactoryDB's CreateMachineView SELECT for every day of the window
(0.37-0.65 s per machine-day), so one month of OEE cost 7 x 31 view-days and exceeded the 30 s
statement timeout.

Fix: ``PostgresRepository.view_day_bundles`` evaluates the view ONCE per day and returns that day's
additive aggregates (status samples, downtime-code samples, power/cutting/operation time, part counts,
SOP rows, alarm records, setup islands). ``AggregatedRepository`` already derives every view-based
metric from such bundles (verified equal to the whole-window FactoryDB queries on real HMC-2 rows). This
module feeds it from a short-lived in-memory memo instead of the persistent mfgai_app store, so
nothing is written anywhere and FactoryDB stays read-only.

* The window is evaluated in chunks of ``CHUNK_DAYS`` view days per statement (per-day additivity makes
  the split exact); each statement stays well inside the statement timeout.
* At most ``max_online_view_days()`` view days per window are evaluated on demand. Longer windows raise
  ``SourceRangeNeedsDailyViews`` up front (UNAVAILABLE with the reason) instead of running for minutes.
  Downtime uses FactoryDB's own raw-history count path for such windows (``covers`` returns False).
* The memo lives for ``MEMO_TTL_SECONDS`` and is keyed by machine, exact window bounds and the settings
  that change the numbers, so it only removes the duplicate evaluations inside one calculation.
"""
from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from typing import Dict, List, Sequence

from .aggregates import AggregatedRepository
from .errors import SourceRangeNeedsDailyViews
from .window import TimeWindow

CHUNK_DAYS = 14
DEFAULT_MAX_ONLINE_VIEW_DAYS = 93
MEMO_TTL_SECONDS = 120.0
MEMO_MAX_ENTRIES = 32
# Measured per machine-day cost of the daily view at MFGAI_FACTORY_WORK_MEM_MB=32 (warm 0.37 s; cold
# cache adds disk reads), used only to tell the user how long an unaggregated range would take.
SECONDS_PER_VIEW_DAY = 0.5


def max_online_view_days() -> int:
    raw = os.environ.get("MFGAI_MAX_ONLINE_VIEW_DAYS", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_MAX_ONLINE_VIEW_DAYS


class _NoStore:
    """AggregatedRepository's store interface with nothing stored (never used for reads of view days)."""

    def get_bundles(self, machine_id, days, key):
        return {}

    def get_shifts(self, machine_id, windows, key):
        return {}

    def put_bundles(self, *a, **k):          # pragma: no cover - never called by this wrapper
        raise RuntimeError("request bundles are not persisted")

    put_shifts = put_bundles


class RequestBundledRepository(AggregatedRepository):
    """PostgresRepository whose view-based metrics share one daily-view evaluation per window."""

    def __init__(self, inner, *, max_days: int | None = None, chunk_days: int = CHUNK_DAYS,
                 ttl_seconds: float = MEMO_TTL_SECONDS, clock=time.monotonic):
        super().__init__(inner, _NoStore(), on_demand_days=0)
        self._max_days = max_days
        self._chunk = max(1, int(chunk_days))
        self._ttl = float(ttl_seconds)
        self._clock = clock
        # not "_memo": that is the parent's method, which every machine lookup calls
        self._window_memo: "OrderedDict[tuple, tuple]" = OrderedDict()
        self._memo_lock = threading.Lock()
        self._compute_locks: Dict[tuple, threading.Lock] = {}

    # -- limits -----------------------------------------------------------------------------------------
    def _limit(self) -> int:
        return self._max_days if self._max_days is not None else max_online_view_days()

    def covers(self, m, w: TimeWindow) -> bool:
        """True when the window's view days can be evaluated on demand within the limit."""
        return self._eligible(m) and len(w.days()) <= self._limit()

    # -- bundles ----------------------------------------------------------------------------------------
    def _window_bundles(self, m, w: TimeWindow) -> List[List[list]]:
        days = w.days()
        if len(days) > self._limit():
            raise SourceRangeNeedsDailyViews(
                f"This period has {len(days)} days of raw history to evaluate with FactoryDB's daily-view "
                f"calculation (about {len(days) * SECONDS_PER_VIEW_DAY / 60:.0f} minute(s) per machine; the "
                f"on-demand limit is {self._limit()} days). FactoryDB has no stored daily results for these dates. "
                "Choose a period of up to that many days, or have the assistant's aggregate store approved and "
                "back-filled (database/migrations/001_mfgai_app_aggregates.sql).")
        key = (m.machine_id, w.start, w.end, self._bundle_key(m))
        now = self._clock()
        with self._memo_lock:
            hit = self._window_memo.get(key)
            if hit is not None and now - hit[0] <= self._ttl:
                self._window_memo.move_to_end(key)
                return hit[1]
            lock = self._compute_locks.setdefault(key, threading.Lock())
        with lock:                                   # concurrent callers of the same window wait, not recompute
            with self._memo_lock:
                hit = self._window_memo.get(key)
                if hit is not None and self._clock() - hit[0] <= self._ttl:
                    return hit[1]
            out: Dict = {}
            for i in range(0, len(days), self._chunk):
                out.update(self._inner.view_day_bundles(m, days[i:i + self._chunk], w.start, w.end))
            bundles = [out.get(d, []) for d in sorted(out)]
            with self._memo_lock:
                self._window_memo[key] = (self._clock(), bundles)
                self._window_memo.move_to_end(key)
                while len(self._window_memo) > MEMO_MAX_ENTRIES:
                    self._window_memo.popitem(last=False)
                self._compute_locks.pop(key, None)
            return bundles

    # -- production screen: not bundle-based; use FactoryDB's batched queries directly -------------------
    def production_screen_rows_batch(self, m, shifts, known_views=None):
        return self._inner.production_screen_rows_batch(m, shifts, known_views=known_views)

    def history_rows_exist_many(self, machine_id, windows):
        return self._inner.history_rows_exist_many(machine_id, windows)

    def uncached_shift_days(self, m, day_windows) -> int:
        return len(list(day_windows))

    def ensure_bundles(self, m, days: Sequence, *, allow_compute_days=None):   # pragma: no cover
        raise RuntimeError("RequestBundledRepository computes bundles per window only")
