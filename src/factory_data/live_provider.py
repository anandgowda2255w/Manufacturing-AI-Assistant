"""Current machine status providers  -  one translation, interchangeable sources.

Architecture
------------
::

    chatbot tool -> ManufacturingService.machine_status -> LiveStatusProvider.read()
                       DashboardLiveStatusProvider  <-- DashboardSource.fetch()  (Dashboard-contract rows)
                                                          |- PostgresDashboardSource    (existing FactoryDB DB)
    UnavailableLiveStatusProvider  (explicit "not connected" placeholder)

Selecting the source (``MFGAI_LIVE_STATUS=database|disabled``) changes nothing above the
provider: the function schemas, conversation logic and response text are identical.

Rules (master instruction sections 4-5)
---------------------------------------
* State is never inferred from historical rows. A database source is CURRENT only when the newest
  ``machinerealtimehistory`` row is within the freshness limit; otherwise STALE / PARTIAL with the state
  withheld.
* UNKNOWN is never OFFLINE; a machine with no row is never defaulted to Running.
* There is no MQTT code in MFGAI. The feed is whatever writes ``machinerealtime`` in the FactoryDB database
  (FactoryDB ingestion, or the machine simulator on the database server).
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Protocol

from .dashboard_contract import duration_to_seconds, validate_row
from .dashboard_source import DashboardSource
from .errors import describe_error, error_code
from .machine_state import map_status_code
from .results import DataClass, Result
from .settings import FactorySettings

class LiveStatusProvider(Protocol):
    def read(self, machine_id: str) -> Result:
        """Return the machine's CURRENT state, or an explicit non-SUCCESS result."""


class UnavailableLiveStatusProvider:
    """Placeholder: no status source is connected."""
    SOURCE = "placeholder:live-status"

    def __init__(self, reason: str = "No machine-status source is connected."):
        self._reason = reason

    def read(self, machine_id: str) -> Result:
        return Result.unavailable(self._reason + " Current machine status cannot be determined.",
                                  reason_code="LIVE_SOURCE_NOT_CONNECTED", source=self.SOURCE,
                                  data_class=DataClass.CURRENT)


def _status_data(machine_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
    state = map_status_code(row.get("status"))
    return {
        "machine_id": machine_id, "machine_name": row.get("machinename"),
        "group": row.get("groupname"), "status_code": row.get("status"), "state": state.value,
        "status_duration": row.get("statusduration"),
        "status_duration_seconds": duration_to_seconds(row.get("statusduration")),
        "alarm_code": row.get("alarmcode"), "alarm_duration": row.get("alarmduration"),
        "downtime_code": row.get("commondtcode"), "downtime_name": row.get("commondowntimename"),
        "program": row.get("mainprogramname"), "current_part_count": row.get("currentpartcount"),
        "target_part_count": row.get("targetpartcount"),
        "dashboard_row": row,                      # the exact contract row, for audit
        "is_current": False,
    }


class DeliveryIntervalTracker:
    """Learns how often new history actually arrives, from the reads themselves.

    The source may deliver in batches (the machine simulator writes every ~30 s although FactoryDB samples every
    5 s), so a fixed "sample interval x 3" limit marked every machine "not current" just before each batch. The
    database has no arrival time, so the interval is observed: each time a machine's newest record moves forward, the
    size of that jump is recorded. A jump spans one or more whole deliveries, so the SMALLEST recent jump is the
    delivery interval (a long pause between page views only produces larger jumps, which the minimum ignores).
    """

    def __init__(self, keep: int = 50):
        import threading
        from collections import deque
        self._lock = threading.Lock()
        self._newest: dict = {}
        self._jumps = deque(maxlen=keep)

    def observe(self, machine_id: str, newest: datetime) -> Optional[float]:
        """Record this read; return the learned delivery interval in seconds (None until a jump was seen)."""
        with self._lock:
            previous = self._newest.get(machine_id)
            if previous is not None and newest > previous:
                self._jumps.append((newest - previous).total_seconds())
            if previous is None or newest > previous:
                self._newest[machine_id] = newest
            return min(self._jumps) if self._jumps else None


DELIVERY_INTERVAL = DeliveryIntervalTracker()


class DashboardLiveStatusProvider:
    """Translate one Dashboard-contract row into a status :class:`Result`."""

    def __init__(self, source: DashboardSource, *, repo=None, settings: Optional[FactorySettings] = None,
                 now: Callable[[], datetime] = datetime.now):
        self._source, self._repo, self._settings, self._now = source, repo, settings, now

    @property
    def source(self) -> DashboardSource:
        return self._source

    def read(self, machine_id: str) -> Result:
        src = getattr(self._source, "source_name", "dashboard")
        try:
            fetched = self._source.fetch(machine_id)
        except Exception as exc:                             # source/service failure, sanitised
            return Result.error(f"Machine status could not be read: {describe_error(exc)}",
                                reason_code=error_code(exc), source=src)
        if not fetched.rows:
            return Result.unavailable(
                "The machine is not available from the FactoryDB dashboard source (unknown or disabled "
                "machine, missing group/category/in-charge/brand setting, or no real-time row), so its "
                "current state cannot be determined.", reason_code="MACHINE_NOT_IN_DASHBOARD",
                source=src, data_class=DataClass.CURRENT)
        row = fetched.rows[0]
        data = _status_data(machine_id, row)
        warnings = [f"Dashboard contract: {p}" for p in validate_row(row)]
        return self._with_freshness(machine_id, data, warnings, src)

    def _with_freshness(self, machine_id: str, data, warnings, src: str) -> Result:
        state = data["state"]
        withheld = {**data, "last_recorded_state": state, "state": None}
        if self._repo is None or self._settings is None:
            return Result.partial(withheld, "FRESHNESS_UNDETERMINED",
                                  "No history source is available to confirm that this row is current.",
                                  source=src, warnings=warnings, data_class=DataClass.CURRENT)
        try:
            newest = self._repo.latest_history_timestamp(machine_id)
        except Exception as exc:
            return Result.error(f"Machine status could not be confirmed as current: {describe_error(exc)}",
                                reason_code=error_code(exc), source=src)
        data["last_history_timestamp"] = newest.isoformat() if newest else None
        withheld["last_history_timestamp"] = data["last_history_timestamp"]
        if newest is None:
            return Result.partial(withheld, "FRESHNESS_UNDETERMINED",
                                  "The real-time row exists but no history timestamp is available, so it "
                                  "cannot be confirmed as current.", source=src, warnings=warnings,
                                  data_class=DataClass.CURRENT)
        limit = self._settings.effective_stale_after_seconds()
        if limit is None:
            return Result.partial(withheld, "FRESHNESS_THRESHOLD_NOT_CONFIGURED",
                                  "No freshness threshold is configured, so the last recorded state cannot "
                                  "be confirmed as current.", source=src, warnings=warnings,
                                  data_class=DataClass.CURRENT)
        # The source may deliver less often than FactoryDB samples (batches): allow the same multiple of the delivery
        # interval actually observed, so a machine is not called "not current" while its next batch is due.
        delivery = DELIVERY_INTERVAL.observe(machine_id, newest)
        if delivery:
            multiplier = getattr(self._settings, "stale_multiplier", 3.0) or 3.0
            limit = max(limit, int(math.ceil(delivery * multiplier)))
            data["delivery_interval_seconds"] = withheld["delivery_interval_seconds"] = int(delivery)
        age = int((self._now() - newest).total_seconds())
        data["age_seconds"] = withheld["age_seconds"] = age
        data["stale_after_seconds"] = withheld["stale_after_seconds"] = limit
        # FactoryDB's configured sample interval: lets the answer separate a briefly late sample from an outage.
        interval = getattr(self._settings, "frequency_seconds", None)
        if interval:
            data["sample_interval_seconds"] = withheld["sample_interval_seconds"] = int(interval)
        if age > limit:
            res = Result.stale(withheld, f"Last data was recorded {age} s ago (limit {limit} s). The last "
                                         f"recorded state was {state}, but that is not the current state.",
                               source=src)
            res.warnings = warnings
            return res
        data["is_current"] = True
        return Result.success(data, source=src, warnings=warnings, data_class=DataClass.CURRENT)
