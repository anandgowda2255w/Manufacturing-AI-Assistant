"""SYNTHETIC FactoryDB service for tests that need machine identities and plausible numbers.

Everything here is invented by the tests (names copied from the archived sample catalogue so existing routing /
ambiguity tests keep their vocabulary). It is NOT FactoryDB data and is only installed through
``backend.manufacturing_source.set_service_for_testing``; the application never builds it.
"""
from datetime import datetime

from tests.support.synthetic_dashboard_source import SyntheticDashboardSource, SyntheticMachine
from factory_data.live_provider import DashboardLiveStatusProvider
from factory_data.repository import DowntimeSetting, SopRow, TimePartCount
from factory_data.service import ManufacturingService
from tests.factory_data_p2.fake_repo import FakeRepo, machine

SYNTHETIC_MACHINES = [
    ("_FACTORY00001D01M13", "VTL-1"), ("_FACTORY00001D01M16", "VTL-2"), ("_FACTORY00001D01M18", "VTL-3"),
    ("_FACTORY00001D01M20", "VTL-4"), ("_FACTORY00001D01M21", "VC-11"), ("_FACTORY00001D01M23", "VC-12"),
    ("_FACTORY00001D01M24", "TMC-2"), ("_FACTORY00001D01M25", "TC-24"), ("_FACTORY00001D01M27", "TC-32"),
    ("_FACTORY00001D01M41", "CY-52"),
]
SYNTHETIC_NOW = datetime(2026, 7, 10, 12, 0, 0)


def make_repo() -> FakeRepo:
    r = FakeRepo()
    r.machines = {mid: machine(mid, machine_name=name) for mid, name in SYNTHETIC_MACHINES}
    r.date_range = {"min": datetime(2026, 4, 1, 0, 0), "max": datetime(2026, 7, 9, 23, 0)}
    r.shift_rows_data = [
        {"slno": 1, "name": "A", "start": datetime(2000, 1, 1, 6), "end": datetime(2000, 1, 1, 14), "total_hours": 8},
        {"slno": 2, "name": "B", "start": datetime(2000, 1, 1, 14), "end": datetime(2000, 1, 1, 22), "total_hours": 8},
        {"slno": 3, "name": "C", "start": datetime(2000, 1, 1, 22), "end": datetime(2000, 1, 1, 6), "total_hours": 8}]
    r.tpc = TimePartCount("_FACTORY00001D01M13", 80000, 40000, 60000, 500)
    r.sop = [SopRow("P1", "A", "W1", "1M", 500, 1.0)]
    r.dt_settings = [DowntimeSetting("1", "Break", 1), DowntimeSetting("4", "Alarm", 2), DowntimeSetting("999", "Others", 2)]
    r.dt_by_code = {"1": 600}
    r.status_secs = {"12": 600, "13": 120}
    r.by_status = {"11": 60000, "12": 600, "13": 120, "B": 100}
    r.diag.__class__  # keep default diagnostics
    r.rej_rows = [{"timestamp": SYNTHETIC_NOW, "rejected_count": 5, "reason": "Burr", "description": "Burr",
                   "user_id": "u", "shift_id": 1, "program": "P"}]
    r.rej_total = 5
    order = {mid: i for i, (mid, _) in enumerate(SYNTHETIC_MACHINES)}

    # machine-dependent synthetic values so ranking/comparison tests really sort (invented, not FactoryDB data)
    r.time_and_part_count = lambda m, w: TimePartCount(m.machine_id, 80000 - 500 * order[m.machine_id],
                                                       40000, 60000 - 1000 * order[m.machine_id],
                                                       300 + 40 * order[m.machine_id])
    r.sop = []
    r.status_seconds_for = {}
    base_status = r.status_seconds_by_status
    r.status_seconds = lambda m, w, code: {"12": 600 + 60 * order[m.machine_id], "13": 120}.get(code, 0)
    r.downtime_seconds_by_code = lambda m, w: {"1": 600 + 60 * order[m.machine_id]}
    r.rejection_total = lambda mid, w: 5 + 3 * order[mid]

    def production_screen_shift_rows(m, w, shift_end, known_views=None, counter_lookback_start=None):
        # Invented counter rows: the Production screen counts each rise in tpct, so a machine gets
        # 2 + its catalogue position parts per shift (machine-dependent, so rankings really sort).
        parts = 2 + order[m.machine_id]
        step = (w.end - w.start) / (parts + 1)
        return [{"machine_id": m.machine_id, "program": "P1", "product_id": "A", "work_order_id": "W1",
                 "standard_cycle_time": "60", "starttime": w.start + n * step, "endtime": w.start + (n + 1) * step,
                 "duration": step, "tpct": n + 1, "tpctcount": 1, "runningtime": 60, "othertime": 0}
                for n in range(parts + 1)]
    r.production_screen_shift_rows = production_screen_shift_rows
    r.rejection_rows = lambda mid, w, shift_id=None, program=None: [
        {"timestamp": SYNTHETIC_NOW, "rejected_count": 5 + 3 * order[mid], "reason": "Burr", "description": "Burr",
         "user_id": "u", "shift_id": 1, "program": "P"}]
    return r


def make_service(now=lambda: SYNTHETIC_NOW) -> ManufacturingService:
    repo = make_repo()
    catalog = lambda: [SyntheticMachine(m.machine_id, m.machine_name) for m in repo.list_machines()]
    provider = DashboardLiveStatusProvider(SyntheticDashboardSource(catalog=catalog,
                                                                    scenario={"as_of": "2026-07-10T12:00:00"}),
                                           repo=repo, settings=repo.settings, now=now)
    return ManufacturingService(repo, provider, now=now)
