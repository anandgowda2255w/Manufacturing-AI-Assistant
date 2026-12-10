"""In-memory TEST DOUBLE for FactoryRepository.

Everything returned here is supplied by the test itself. It is not FactoryDB data
and is never used outside tests.
"""
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from factory_data.machine_config import MachineConfig
from factory_data.repository import (AlarmEpisode, AlarmEpisodes, AlarmSample, AlarmSetting, CounterDiagnostics, DowntimeSetting,
                                SopRow, TimePartCount)
from factory_data.settings import FactorySettings


def machine(mid="M1", **kw) -> MachineConfig:
    base = dict(machine_id=mid, machine_name=f"Machine {mid}", group_id=1, brand_id=1,
                history_type=1, time_calculation_type=1, ignore_alarms=False,
                pwr_max=60, opr_max=60, cut_max=60)
    base.update(kw)
    return MachineConfig(**base)


class FakeRepo:
    def __init__(self, settings: Optional[FactorySettings] = None):
        self.settings = settings or FactorySettings(frequency_seconds=5, max_diff_part_count=1000,
                                                    oee_perf_calc=0, default_msg_seconds=60,
                                                    frequency_seconds_raw=1)
        self.machines: Dict[str, MachineConfig] = {"M1": machine("M1")}
        self.missing_view_days: set = set()
        self.history_exists = True
        self.tpc: Optional[TimePartCount] = TimePartCount("M1", 7200, 3600, 5400, 100)
        self.sop: List[SopRow] = []
        self.diag = CounterDiagnostics(10, 10, 0, 0, 0, 3600, ())
        self.status_secs: Dict[str, int] = {"12": 600, "13": 120, "11": 5400}
        self.by_status: Dict[str, int] = {"11": 5400, "12": 600, "13": 120, "B": 480}
        self.dt_by_code: Dict[str, int] = {}
        self.direct_dt = {"status_seconds_by_status": dict(self.by_status),
                          "downtime_seconds_by_code": dict(self.dt_by_code)}
        self.direct_downtime_calls = 0
        self.code_secs: Dict[str, int] = {}
        self.setup_events = 0
        self.alarm_rows: List[AlarmSample] = []
        self.alarm_eps = AlarmEpisodes((), 'status', 'orgstatus not requested', 'machinerealtimehistory', 10, 0)
        self.alarm_calls = []
        self.dt_settings: List[DowntimeSetting] = []
        self.alarm_settings_rows: List[AlarmSetting] = []
        self.rej_rows: List[Dict[str, Any]] = []
        self.rej_total: Optional[int] = None
        self.shift_rows_data: List[Dict[str, Any]] = []
        self.latest_ts: Optional[datetime] = None
        self.realtime: Optional[Dict[str, Any]] = None
        self.hist_at: Optional[Dict[str, Any]] = None
        self.order_data: List[Dict[str, Any]] = []
        self.input_only_data: List[Dict[str, Any]] = []
        self.missing_cols: List[str] = []
        self.date_range = None
        self.raise_on: set = set()

    def _maybe_raise(self, name):
        if name in self.raise_on:
            raise RuntimeError("simulated source failure")

    def get_machine(self, machine_id):
        self._maybe_raise("get_machine")
        return self.machines.get(machine_id)

    def list_machines(self, include_disabled=False):
        return [m for m in self.machines.values() if include_disabled or m.enabled]

    def existing_views(self, machine_id, days):
        return [d for d in days if d not in self.missing_view_days]

    def view_locations(self, machine_id, days):
        return {}

    def history_rows_exist(self, machine_id, w):
        return self.history_exists

    def machine_history_rows_exist(self, m, w):
        return self.history_exists

    def time_and_part_count(self, m, w):
        self._maybe_raise("time_and_part_count")
        return self.tpc

    def sop_rows(self, m, w):
        return self.sop

    def counter_diagnostics(self, m, w):
        return self.diag

    def status_seconds(self, m, w, status_code):
        return self.status_secs.get(status_code, 0)

    def status_seconds_by_status(self, m, w):
        return self.by_status

    def downtime_seconds_by_code(self, m, w):
        return self.dt_by_code

    def direct_history_downtime(self, m, w):
        self._maybe_raise("direct_history_downtime")
        self.direct_downtime_calls += 1
        return self.direct_dt

    def downtime_seconds_for_code(self, m, w, code, history_type=1):
        return self.code_secs.get(code, 0)

    def setup_episode_count(self, m, w):
        return self.setup_events

    def alarm_samples(self, m, w):
        return self.alarm_rows

    def alarm_episodes(self, m, w, use_orgstatus='auto'):
        self.alarm_calls.append(use_orgstatus)
        return self.alarm_eps

    def downtime_settings(self):
        return self.dt_settings

    def alarm_settings(self, brand_id):
        return self.alarm_settings_rows

    def rejection_rows(self, machine_id, w, shift_id=None, program=None):
        return self.rej_rows

    def rejection_total(self, machine_id, w):
        return self.rej_total

    def shift_rows(self):
        return self.shift_rows_data

    def latest_history_timestamp(self, machine_id):
        return self.latest_ts

    def history_status_at(self, machine_id, at):
        return self.hist_at

    def realtime_row(self, machine_id):
        self._maybe_raise("realtime_row")
        return self.realtime

    def order_rows(self, filters):
        return self.input_only_data if filters.get("input_only") else self.order_data

    def dashboard_rows(self, machine_id=None):
        """Dashboard-contract row built from ``self.realtime`` (test supplied); [] when no realtime row."""
        self._maybe_raise("realtime_row")
        if self.realtime is None or (machine_id is not None and self.realtime.get("machine_id") != machine_id):
            return []
        from factory_data.dashboard_contract import format_duration
        from tests.support.synthetic_dashboard_source import SyntheticDashboardSource, SyntheticMachine
        rt = self.realtime
        src = SyntheticDashboardSource(catalog=lambda: [SyntheticMachine(rt["machine_id"], "Machine " + rt["machine_id"])],
                                       scenario={"as_of": "2026-01-01T00:00:00"})
        row = dict(src.fetch(rt["machine_id"]).rows[0])
        row.update(status=rt["status"], statusduration=format_duration(rt.get("status_duration") or 0),
                   alarmcode=rt.get("alarm_code") or "NA")
        return [row]

    def server_now(self):
        from datetime import datetime
        return getattr(self, 'now_value', None) or datetime.now()

    def history_date_range(self):
        return self.date_range

    def machine_history_date_range(self, machine_id):
        # The analytics fake uses one fixture range for its configured machine set.
        return self.date_range

    def order_missing_columns(self):
        return self.missing_cols
