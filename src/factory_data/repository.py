"""Data access for the deterministic P2 calculations.

Two things live here:

1. :class:`FactoryRepository` - the interface the calculation modules depend on.
   The calculations never touch a database driver, so they can be tested with
   an in-memory fake and the data source can be swapped without rewriting a
   feature.
2. :class:`PostgresRepository` - the FactoryDB implementation. Every query is a
   parameterised port of a verified FactoryDB query (FactoryWebAPI
   ``DBConnection.cs``). The FactoryDB original is named in each
   method docstring. Values are never concatenated into SQL; only daily-view
   identifiers are composed, and those are validated by ``window.view_name`` and
   quoted with ``psycopg2.sql.Identifier``.

Deliberate differences from FactoryDB:

* Queries return ``None`` / an empty list when nothing matches, instead of
  FactoryDB's ``ExecuteGetQueryfield(..., 0)`` which turns "no rows" into 0.
* A window can span any number of calendar days; FactoryDB supports two.
* Missing daily views are reported explicitly (``existing_views``) instead of
  being skipped silently.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from .machine_config import MachineConfig, DEVICE_SETTINGS_SQL
from .settings import FactorySettings
from .window import TimeWindow, view_name


# Row types returned to the calculation layer
@dataclass(frozen=True)
class TimePartCount:
    """Result of FactoryDB ``GetTimeAndPartCountDetailsMaterilizedView``.

    ``tpt``/``tct``/``tot`` are seconds (power time, cutting time, operation
    time). ``tpct`` is the part count (already multiplied by the yield
    coefficient per FactoryDB). Any value may be None when FactoryDB's SQL
    produced NULL (no valid counter readings).
    """
    machine_id: str
    tpt: Optional[float]
    tct: Optional[float]
    tot: Optional[float]
    tpct: Optional[float]


@dataclass(frozen=True)
class SopRow:
    """One row of FactoryDB ``GetSOPDetails``."""
    program: str
    product_id: str
    work_order_id: str
    std_cycle_time: str
    tpct: float
    yield_coefficient: float


@dataclass(frozen=True)
class CounterDiagnostics:
    """Transparency figures about part-count deltas in the window."""
    intervals: int
    counted_intervals: int
    negative_intervals: int       # tpct < 0   (counter decrease / reset)
    jump_intervals: int           # tpct >= MaxDiffPartCount (counter jump)
    null_intervals: int           # tpct IS NULL (missing counter reading)
    sampled_seconds: int          # sum(cntstatus) * frequency
    covered_days_missing: Tuple[date, ...]


@dataclass(frozen=True)
class DowntimeSetting:
    code: str
    name: str
    type: int          # 1 effective, 2 general invalid, 3 special invalid


@dataclass(frozen=True)
class AlarmSetting:
    code: str
    brand_id: int
    description: str
    ignore: bool


@dataclass(frozen=True)
class AlarmEpisode:
    """One FactoryDB alarm-count unit (type-1 sample record or type-2 gap-island group)."""
    alarm_code: str
    start: datetime
    end: datetime            # timestamp of the last row of the episode
    samples: int


@dataclass(frozen=True)
class AlarmEpisodes:
    episodes: Tuple[AlarmEpisode, ...]
    status_source: str       # FactoryDB alarm counts use 'status'
    source_note: str
    source_table: str
    rows: int
    duplicates_removed: int


@dataclass(frozen=True)
class AlarmSample:
    """One status='13' sample (history type 2) or view row (history type 1)."""
    start: datetime
    end: Optional[datetime]
    alarm_code: str
    samples: int          # cntstatus for view rows, 1 for raw rows


# Interface
class FactoryRepository(Protocol):
    settings: FactorySettings

    def get_machine(self, machine_id: str) -> Optional[MachineConfig]: ...
    def excluded_enabled_machines(self) -> List[str]: ...
    def list_machines(self, include_disabled: bool = False) -> List[MachineConfig]: ...
    def existing_views(self, machine_id: str, days: Sequence[date]) -> List[date]: ...
    def view_locations(self, machine_id: str, days: Sequence[date]) -> dict: ...   # optional: schemas holding each view name
    def history_rows_exist(self, machine_id: str, window: TimeWindow) -> bool: ...
    def machine_history_rows_exist(self, m: MachineConfig, window: TimeWindow) -> bool: ...
    def time_and_part_count(self, m: MachineConfig, w: TimeWindow) -> Optional[TimePartCount]: ...
    def sop_rows(self, m: MachineConfig, w: TimeWindow) -> List[SopRow]: ...
    def counter_diagnostics(self, m: MachineConfig, w: TimeWindow) -> CounterDiagnostics: ...
    def status_seconds(self, m: MachineConfig, w: TimeWindow, status_code: str) -> int: ...
    def downtime_seconds_by_code(self, m: MachineConfig, w: TimeWindow) -> Dict[str, int]: ...
    def downtime_seconds_for_code(self, m: MachineConfig, w: TimeWindow, code: str,
                                  history_type: int = 1) -> int: ...
    def setup_episode_count(self, m: MachineConfig, w: TimeWindow) -> int: ...
    def alarm_episodes(self, m: MachineConfig, w: TimeWindow, use_orgstatus: str = "auto") -> AlarmEpisodes: ...
    def downtime_settings(self) -> List[DowntimeSetting]: ...
    def alarm_settings(self, brand_id: int) -> List[AlarmSetting]: ...
    def rejection_rows(self, machine_id: str, w: TimeWindow, shift_id: Optional[int] = None,
                       program: Optional[str] = None) -> List[Dict[str, Any]]: ...
    def rejection_total(self, machine_id: str, w: TimeWindow) -> Optional[int]: ...
    def shift_rows(self) -> List[Dict[str, Any]]: ...
    def latest_history_timestamp(self, machine_id: str) -> Optional[datetime]: ...
    def latest_alarm_history_timestamp(self, m: MachineConfig) -> Optional[datetime]: ...
    def history_status_at(self, machine_id: str, at: datetime) -> Optional[Dict[str, Any]]: ...
    def status_seconds_by_status(self, m: MachineConfig, w: TimeWindow) -> Dict[str, int]: ...
    def realtime_row(self, machine_id: str) -> Optional[Dict[str, Any]]: ...
    def server_now(self) -> datetime: ...
    def dashboard_rows(self, machine_id: Optional[str] = None) -> List[Dict[str, Any]]: ...
    def history_date_range(self) -> Optional[Dict[str, Any]]: ...
    def machine_history_date_range(self, machine_id: str) -> Optional[Dict[str, Any]]: ...
    def order_rows(self, filters: Dict[str, Any]) -> List[Dict[str, Any]]: ...
    def production_output_rows(self, filters: Dict[str, Any]) -> List[Dict[str, Any]]: ...
    def order_missing_columns(self) -> List[str]: ...


def __getattr__(name):          # lazy re-export (avoids a circular import)
    if name == "PostgresRepository":
        from .postgres_repository import PostgresRepository
        return PostgresRepository
    raise AttributeError(name)
