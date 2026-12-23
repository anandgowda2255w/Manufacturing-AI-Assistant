"""Runs the P2 SQL against a real PostgreSQL using the SYNTHETIC fixture (pg_fixture.py).

Skipped automatically when no PostgreSQL is reachable (set MFGAI_TEST_PG_DSN to enable).
Expected values are hand-calculated from the fixture rows; see comments.
"""
from datetime import date, datetime
import pytest

psycopg2 = pytest.importorskip("psycopg2")
from factory_data import alarms, downtime, machine_status, oee, orders, production, rejections, setup_time, shifts
from factory_data.dashboard_source import PostgresDashboardSource
from factory_data.live_provider import DashboardLiveStatusProvider
from factory_data.repository import PostgresRepository
from factory_data.results import Status
from factory_data.service import ManufacturingService
from factory_data.settings import load_settings
from factory_data.window import TimeWindow
from tests.factory_data_p2 import pg_fixture as fx

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))          # AT = 28800
NOW = lambda: datetime(2026, 10, 2, 9)


@pytest.fixture(scope="module")
def repo():
    try:
        conn = fx.connect()
    except Exception as exc:                                                 # pragma: no cover
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    fx.load(conn)
    conn.autocommit = False
    cur = conn.cursor(); cur.execute("SET search_path TO mfgai_it"); conn.commit()
    r = PostgresRepository(conn, load_settings(conn, stale_after_seconds=600))
    yield r
    conn.close()


def test_settings_and_machine_config_read_from_database(repo):
    s = repo.settings
    assert (s.frequency_seconds, s.max_diff_part_count, s.oee_perf_calc, s.default_msg_seconds) == (5, 1000, 0, 60)
    assert s.frequency_seconds_raw == 1 and s.effective_stale_after_seconds() == 600
    m = repo.get_machine("M-001")
    assert (m.history_type, m.time_calculation_type, m.ignore_alarms, m.cut_max) == (1, 1, False, 1000)
    assert repo.get_machine("nope") is None and len(repo.list_machines()) == 3        # M-004 is disabled
    assert len(repo.list_machines(include_disabled=True)) == 5 and repo.get_machine("M-004").enabled is False
    # U-22: an ENABLED machine whose group record is missing is invisible to FactoryDB's reports -> not in the catalogue,
    # but reported, and still reachable by an explicit lookup
    assert "M-005" not in [m.machine_id for m in repo.list_machines()]
    assert repo.excluded_enabled_machines() == ["M-005"] and repo.get_machine("M-005").enabled is True


def test_daily_view_availability_and_history_presence(repo):
    days = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 3, 4)).days()
    assert repo.existing_views("M-001", days) == [date(2026, 10, 1), date(2026, 10, 2)]
    assert repo.history_rows_exist("M-001", W) is True


def test_production_time_and_counters_hand_calculated(repo):
    # tpt = 680 samples (status != 'B') * 5 = 3400 ; tot = 500*5 = 2500 ; tct = 400+380 = 780
    # tpct = (10+12) + 5 (the -3 reset and 5000 jump are excluded) = 27
    tpc = repo.time_and_part_count(repo.get_machine("M-001"), W)
    assert (tpc.tpt, tpc.tot, tpc.tct, tpc.tpct) == (3400, 2500, 780, 27)
    d = repo.counter_diagnostics(repo.get_machine("M-001"), W)
    assert (d.intervals, d.counted_intervals, d.negative_intervals, d.jump_intervals, d.null_intervals) == (12, 10, 1, 1, 0)
    assert d.sampled_seconds == 730 * 5


def test_production_feature_reports_exclusions(repo):
    r = production.get_production(repo, "M-001", W)
    assert r.status == Status.SUCCESS and r.data["part_count"] == 27
    assert {p["program"]: p["part_count"] for p in r.data["by_program"]} == {"P1": 22, "P2": 5}
    assert any("decrease/reset" in w for w in r.warnings) and any("jump" in w for w in r.warnings)
    assert any("Recorded coverage is 3650 s" in w for w in r.warnings)


def test_period_boundary_includes_buckets_by_start_time_inclusive(repo):
    # window ending exactly at 06:15 includes the 06:15 bucket (BETWEEN is inclusive)
    r = production.get_production(repo, "M-001", TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 6, 15)))
    assert r.data["part_count"] == 22
    r = production.get_production(repo, "M-001", TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 6, 14, 59)))
    assert r.data["part_count"] == 10


def test_multi_day_window_unions_both_views_and_flags_missing_third(repo):
    w2 = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4))     # only day-2 view has rows in range
    assert production.get_production(repo, "M-001", w2).data["part_count"] == 3
    w3 = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 3, 4))
    r = production.get_production(repo, "M-001", w3)
    # Day 3 has no view, so FactoryDB's view SELECT runs over the raw history instead: day 2 still gives 8 - 5 = 3.
    # Days 1 (after 20:00) and 3 have no records at all: reported as uncovered, never as zero production.
    assert r.status == Status.PARTIAL and r.reason_code == "HISTORICAL_DATES_WITHOUT_RECORDS"
    assert r.data["part_count"] == 3 and any("CreateMachineView" in w for w in r.warnings)


def test_a_missing_view_is_rebuilt_from_history_hand_calculated(repo):
    # Four samples 5 s apart, all working, counter 10, 10, 12, 13: 0 + 2 + 1 = 3 parts in 4 x 5 = 20 s
    cur = repo._conn.cursor()
    cur.executemany("INSERT INTO machinerealtimehistory(timestamp1, machineid, status, alarmcode, mainprogramname, "
                    "currentpartcounttotal) VALUES (%s,'M-003','11','NA','P9',%s)",
                    [(datetime(2026, 10, 4, 6, 0, 5 * i), c) for i, c in enumerate(("10", "10", "12", "13"))])
    repo._conn.commit()
    w = TimeWindow(datetime(2026, 10, 4, 6), datetime(2026, 10, 4, 7))
    try:
        assert repo.existing_views("M-003", [date(2026, 10, 4)]) == []
        r = production.get_production(repo, "M-003", w)
        assert r.status == Status.SUCCESS and r.data["part_count"] == 3
        assert {p["program"]: p["part_count"] for p in r.data["by_program"]} == {"P9": 3}
        d = repo.counter_diagnostics(repo.get_machine("M-003"), w)
        assert d.sampled_seconds == 20 and d.negative_intervals == d.jump_intervals == 0
    finally:
        cur.execute("DELETE FROM machinerealtimehistory WHERE machineid='M-003' AND timestamp1 >= '2026-10-04'")
        repo._conn.commit()


def test_history_without_counters_is_never_zero_production(repo):
    w_none = TimeWindow(datetime(2026, 10, 3, 6), datetime(2026, 10, 3, 14))      # no view, no history
    assert production.get_production(repo, "M-001", w_none).status == Status.NO_DATA
    w_hist = TimeWindow(datetime(2026, 10, 1, 13), datetime(2026, 10, 1, 14))     # history rows at 13:00/13:30
    cur = repo._conn.cursor()
    cur.execute("ALTER TABLE m_001_20261001 RENAME TO m_001_20261001_x"); repo._conn.commit()
    try:
        r = production.get_production(repo, "M-001", w_hist)
        assert r.status == Status.PARTIAL and r.reason_code == "COUNTER_READINGS_MISSING"
        assert r.data["part_count"] is None
    finally:
        cur = repo._conn.cursor()
        cur.execute("ALTER TABLE m_001_20261001_x RENAME TO m_001_20261001"); repo._conn.commit()


def test_oee_for_raw_data_machine_does_not_fail_on_missing_views(repo):
    r = oee.get_oee(repo, "M-002", TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 6, 1)), now=NOW)
    assert r.status in (Status.SUCCESS, Status.PARTIAL) and r.status != Status.ERROR
    # U-08: setup/load-unload come from daily views only; this raw-data machine has none -> unavailable, not 0
    if r.data:
        assert r.data['capacity_utilisation_pct'] is None


def test_status_time_and_reason_aggregation(repo):
    m = repo.get_machine("M-001")
    assert repo.status_seconds(m, W, "12") == 150 * 5 and repo.status_seconds(m, W, "13") == 30 * 5
    assert repo.downtime_seconds_by_code(m, W) == {"2": 600, "1": 150}
    assert repo.downtime_seconds_for_code(m, W, "2") == 600 and repo.downtime_seconds_for_code(m, W, "3") == 0
    assert repo.setup_episode_count(m, W) == 2


def test_downtime_feature(repo):
    r = downtime.get_downtime(repo, "M-001", W)
    by = {x["code"]: x["seconds"] for x in r.data["reasons"]}
    assert by == {"2": 600, "1": 150, "4": 150}
    assert r.data["total_downtime_seconds"] == 750 + 150 and r.data["idle_seconds"] == 750
    assert r.data["seconds_by_downtime_type"] == {"effective": 750, "general_invalid": 150, "special_invalid": 0}


def test_oee_end_to_end_hand_calculated(repo):
    # AT=28800 PT=3400 CT=780 OT=2500 ; TGIT=150 (alarm code 4, type 2) TSIT=0 ; MOT=25400
    # temp = 28800-150-0-25400 = 3250 ; A = 3250/(28800-0-25400) = 3250/3400
    # SOP = 30*22 + 60*5 = 960 ; P = 960/3250 ; parts=27 ; rejected = 1+2+5 = 8 ; Q = 19/27
    r = oee.get_oee(repo, "M-001", W, now=NOW)
    assert r.status == Status.SUCCESS and r.is_final
    d = r.data
    assert d["availability"] == pytest.approx(3250 / 3400)
    assert d["performance"] == pytest.approx(960 / 3250)
    assert d["quality"] == pytest.approx(19 / 27)
    assert d["oee"] == pytest.approx((3250 / 3400) * (960 / 3250) * (19 / 27))
    assert d["utilisation_pct"] == round(2500 / 3400 * 100, 2)
    assert d["effective_utilisation_pct"] == round(780 / 3400 * 100, 2)
    assert d["capacity_utilisation_pct"] == round((2500 + 600) / 3400 * 100, 2)      # min(600+0, 900)
    assert d["inputs_seconds"]["SOP"] == 960


def test_in_progress_oee_against_real_sql_is_not_final(repo):
    r = oee.get_oee(repo, "M-001", W, now=lambda: datetime(2026, 10, 1, 12, 0))
    assert r.status == Status.PARTIAL and r.reason_code in ("DATA_STALE", "PERIOD_IN_PROGRESS") and not r.is_final


def test_type_one_alarm_records_use_factory_data_status_13_row_count(repo):
    r = alarms.get_alarm_history(repo, "M-001", W)
    d = r.data
    assert r.status == Status.SUCCESS and d["status_source"] == "status"
    # FactoryDB type-1 counts each daily-view status-13 row. orgstatus-only 103 rows do not count;
    # The day-1 view holds two status-13 rows, both code 101; the ignored code 102 is only in the raw history,
    # which type 1 does not count, so nothing is hidden here.
    assert [(e["alarm_code"], e["samples"]) for e in d["events"]] == [("101", 1), ("101", 1)]
    assert d["alarm_count"] == 2 and d["ignored_episode_count"] == 0 and d["source_table"] == "machinerealtimehistory"
    assert d["events"][0]["description"] == "Spindle overload" and d["events"][0]["duration_seconds"] == 5


def test_alarm_history_always_uses_factory_data_status_field(repo):
    d = alarms.get_alarm_history(repo, "M-001", W, use_orgstatus="off").data
    assert d["status_source"] == "status"
    assert [(e["alarm_code"], e["samples"]) for e in d["events"]] == [("101", 1), ("101", 1)]


def test_orgstatus_does_not_override_factory_data_alarm_count_status(repo):
    null_org = alarms.get_alarm_history(repo, "M-003", TimeWindow(datetime(2026, 10, 1, 8, 59), datetime(2026, 10, 1, 9, 1)))
    assert null_org.status == Status.NO_DATA


def test_alarm_history_for_a_raw_data_machine_uses_machinerawdata(repo):
    w = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 6, 1))
    d = alarms.get_alarm_history(repo, "M-002", w).data
    assert d["source_table"] == "machinerawdata" and d["status_source"] == "status"
    assert "reads status" in d["status_source_reason"]
    # 102 forms its own group between the 101 groups, then the existing ignore setting hides it.
    assert d["alarm_count"] == 2 and d["ignored_episode_count"] == 1 and d["counting_unit"] == "groups"
    assert [(e["alarm_code"], e["samples"]) for e in d["events"]] == [("101", 2), ("101", 1)]


def test_alarm_history_with_no_history_rows_is_no_data(repo):
    w = TimeWindow(datetime(2026, 10, 5, 6), datetime(2026, 10, 5, 7))
    assert alarms.get_alarm_history(repo, "M-001", w).status == Status.NO_DATA


def test_setup_time_feature_with_planned_value_kept_separate(repo):
    r = setup_time.get_setup_time(repo, "M-001", W, order="100123")
    d = r.data
    assert d["actual_setup_seconds"] == 600 and d["setup_event_count"] == 2
    assert d["planned_setup"][0]["planned_setup_raw"] == "45"
    assert d["planned_setup"][0]["execution_setup_raw"] is None          # sctsetuptime column absent in this schema


def test_rejections_total_and_reasons(repo):
    r = rejections.get_rejections(repo, "M-001", W)
    assert r.data["total_rejected"] == 8 and r.data["unmatched_reason_quantity"] == 5
    assert {x["reason"]: x["quantity"] for x in r.data["by_reason"]} == {"Crack": 2, "Burr": 1}
    # shift filter uses the joined rows only (the 'Unlisted' reason has no definition) -> 1 + 2
    assert rejections.get_rejections(repo, "M-001", W, shift_id=1).data["total_rejected"] == 3
    assert repo.rejection_total("M-001", TimeWindow(datetime(2026, 10, 5), datetime(2026, 10, 6))) is None


def test_shift_rows_use_enabled_shifts_only_and_cross_midnight(repo):
    r = shifts.get_shift_windows(repo, date(2026, 10, 1))
    assert [s["name"] for s in r.data["shifts"]] == ["A", "B", "C"]            # 'Off' (enable1=false) excluded
    assert r.windows[2].end == datetime(2026, 10, 2, 6)


def test_orders_with_missing_optional_columns(repo):
    r = orders.get_order_progress(repo, order="100123")
    t = r.data["tasks"][0]
    assert t["status"] == "In Progress" and t["completion_ratio"] == 0.25 and t["machine_id"] == "M-001"
    assert t["planned_quantity"] == 200 and t["material_code"] == "MAT-1" and t["input_row_id"] == 1
    assert t["produced_quantity"] == 50 and t["task_rejected_quantity"] == 2
    assert t["exported"] is True
    assert any("sctsetuptime" in w for w in r.warnings)
    only = orders.get_order_progress(repo, order="100124")
    assert only.data["execution"] == "no execution records" and only.data["planned_quantity"] == 50
    assert orders.get_order_progress(repo, order="999").status == Status.NO_DATA


def test_historical_status_and_current_status_staleness(repo):
    h = machine_status.get_historical_machine_status(repo, "M-001", datetime(2026, 10, 1, 13, 10))
    assert h.data["state"] == "IDLE" and h.data["original_status_code"] == "13"
    live = DashboardLiveStatusProvider(PostgresDashboardSource(repo), repo=repo, settings=repo.settings, now=lambda: datetime(2026, 10, 14, 10))
    cur = machine_status.get_current_machine_status(repo, live, "M-001")
    assert cur.status == Status.STALE and cur.data["state"] is None and cur.data["last_recorded_state"] == "IDLE"
    fresh = DashboardLiveStatusProvider(PostgresDashboardSource(repo), repo=repo, settings=repo.settings, now=lambda: datetime(2026, 10, 1, 13, 31))
    fr = machine_status.get_current_machine_status(repo, fresh, "M-001")
    assert fr.status == Status.SUCCESS and fr.data["state"] == "IDLE" and fr.data["is_current"] is True
    assert fr.data["status_duration_seconds"] == 771 * 3600 + 57 * 60 + 44 and fr.data["downtime_name"] == "Others(999)"


def test_status_breakdown(repo):
    r = machine_status.get_status_breakdown(repo, "M-001", W)
    assert r.data["seconds_by_state"] == {"WORKING": 2500, "IDLE": 750, "ALARM": 150, "OFFLINE": 250}


def test_history_type_2_raw_data_paths(repo):
    m = repo.get_machine("M-002"); w = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 6, 1))
    tpc = repo.time_and_part_count(m, w)
    # Millisecond counters, max - min over the eight rows before the 'B' row (06:00:00 to 06:00:35):
    # power 1035000 - 1000000 = 35 s, cutting 103000 - 100000 = 3 s, operation 504000 - 500000 = 4 s, parts 12 - 10
    assert (tpc.tpt, tpc.tct, tpc.tot, tpc.tpct) == (35, 3, 4, 2)
    # rows x devicerawdatasettings frequency (1 s): two idle rows, four alarm rows
    assert repo.status_seconds(m, w, "12") == 2 and repo.status_seconds(m, w, "13") == 4
    assert repo.downtime_seconds_by_code(m, w) == {"2": 2}
    a = alarms.get_alarm_history(repo, "M-002", w)
    # 101, 101, (102 ignored), 101 -> two groups of code 101, as in the raw-data alarm test above
    assert a.data["alarm_count"] == 2 and {e["alarm_code"] for e in a.data["events"]} == {"101"}


def test_time_calculation_type_3_uses_delta_columns_with_factory_data_threshold_quirk(repo):
    # powerontime_diff=5 on every row (<= pwrmax 10): 12 rows -> 60 ; cuttingtime_diff bounded by oprmax (quirk):
    # 400+380 = 780 ; operationtime_diff=3 on all rows bounded by cutmax: 36
    tpc = repo.time_and_part_count(repo.get_machine("M-003"), W)
    assert (tpc.tpt, tpc.tct, tpc.tot) == (60, 780, 36)


def test_service_over_real_sql_and_injection_safety(repo):
    s = ManufacturingService(repo, now=NOW)
    r = s.production(["M-001", "M-003"], W)
    assert r.status == Status.SUCCESS and r.data["plant"]["total_part_count"] == 54
    bad = s.production(["M-001'; DROP TABLE devicesettings; --"], W)
    assert bad.status == Status.INVALID_INPUT and repo.get_machine("M-001") is not None
