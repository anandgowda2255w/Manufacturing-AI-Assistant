from datetime import datetime, timedelta
from factory_data import oee
from factory_data.repository import DowntimeSetting, SopRow, TimePartCount
from factory_data.results import Status, DataClass
from factory_data.settings import FactorySettings
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))      # AT = 28800
AFTER = lambda: datetime(2026, 10, 2, 9)


def repo():
    r = FakeRepo()
    r.tpc = TimePartCount("M1", 27000, 15000, 21600, 100)
    r.sop = [SopRow("P1", "A", "W1", "1M", 90, 1.0)]                  # SOP=5400, parts 90
    r.dt_settings = [DowntimeSetting("1", "Break", 2), DowntimeSetting("5", "Audit", 3)]
    r.dt_by_code = {"1": 1800}
    r.status_secs = {"12": 1800, "13": 0}
    r.code_secs = {"2": 600, "3": 300}
    r.rej_total = 9
    return r


def test_historical_oee_end_to_end_hand_calculated():
    r = oee.get_oee(repo(), "M1", W, now=AFTER)
    assert r.status == Status.SUCCESS and r.is_final and r.data_class == DataClass.HISTORICAL
    d = r.data
    # TGIT=1800 (type 2), MOT=1800, temp=25200 ; A=25200/27000 ; P=5400/25200 ; Q=(90-9)/90
    assert d["availability"] == (25200 / 27000)
    assert d["performance"] == 5400 / 25200
    assert d["quality"] == 81 / 90
    assert round(d["oee_pct"], 2) == round(100 * (25200 / 27000) * (5400 / 25200) * 0.9, 2)
    assert d["utilisation_pct"] == 80.0 and d["capacity_utilisation_pct"] == round((21600 + 900) / 27000 * 100, 2)
    assert d["inputs_seconds"]["TGIT"] == 1800 and d["inputs_seconds"]["SOP"] == 5400


def test_special_invalid_type_3_is_tsit():
    rp = repo(); rp.dt_by_code = {"1": 1800, "5": 1000}
    d = oee.get_oee(rp, "M1", W, now=AFTER).data
    assert d["inputs_seconds"]["TGIT"] == 1800 and d["inputs_seconds"]["TSIT"] == 1000


def test_no_rejection_rows_counts_as_zero_with_explanation():
    rp = repo(); rp.rej_total = None
    r = oee.get_oee(rp, "M1", W, now=AFTER)
    assert r.data["rejected_count"] == 0 and any("taken as 0" in w for w in r.warnings)


def test_perf_calc_1_zero_power_time_is_partial_with_no_oee():
    rp = repo(); rp.settings = FactorySettings(5, 1000, oee_perf_calc=1, default_msg_seconds=60)
    rp.tpc = TimePartCount("M1", 0, 0, 0, 0)
    r = oee.get_oee(rp, "M1", W, now=AFTER)
    assert r.status == Status.PARTIAL and r.reason_code == "PERFORMANCE_UNDEFINED"
    assert r.data["oee"] is None and r.data["performance"] is None and not r.is_final
    u = oee.get_utilisation(rp, "M1", W, now=AFTER)
    assert u.status == Status.SUCCESS and u.data["utilisation_pct"] == 0.0     # PT=0 convention


def test_no_signal_period_is_factory_datas_zero_oee_with_the_reason():
    # VC-9, 23 June 2026: every record 'B' - FactoryDB's OEE report shows availability 0, performance 0, quality 100,
    # OEE 0 (its NULL sums become 0). Same values here, flagged as a no-signal period.
    for tpc in (TimePartCount("M1", None, None, None, None), TimePartCount("M1", 0.0, None, 0.0, 0.0)):
        rp = repo(); rp.tpc = tpc
        r = oee.get_oee(rp, "M1", W, now=AFTER)
        assert r.data["oee_pct"] == 0.0 and r.data["availability_pct"] == 0.0
        assert r.data["performance_pct"] == 0.0                 # quality follows the (fake) part rows
        assert r.data["no_signal"] is True and any("no signal" in w for w in r.warnings)


def test_power_time_with_missing_counters_is_still_partial():
    rp = repo(); rp.tpc = TimePartCount("M1", 3600.0, None, None, 5.0)
    r = oee.get_oee(rp, "M1", W, now=AFTER)
    assert r.status == Status.PARTIAL and r.reason_code == "TIME_OR_COUNTER_READINGS_MISSING"


def test_no_records_is_no_data():
    rp = repo(); rp.tpc = None
    assert oee.get_oee(rp, "M1", W, now=AFTER).status == Status.NO_DATA


def test_future_period_is_invalid():
    r = oee.get_oee(repo(), "M1", W, now=lambda: datetime(2026, 9, 1))
    assert r.status == Status.INVALID_INPUT and r.reason_code == "PERIOD_IN_FUTURE"


def test_period_in_progress_is_never_a_final_oee():
    now = datetime(2026, 10, 1, 10, 0, 0)
    rp = repo(); rp.latest_ts = now - timedelta(seconds=30)
    r = oee.get_oee(rp, "M1", W, now=lambda: now)
    assert r.status == Status.PARTIAL and r.reason_code == "PERIOD_IN_PROGRESS" and not r.is_final
    assert r.data_class == DataClass.MIXED and r.data["oee"] is not None
    assert r.window_end == W.end                      # requested end preserved
    assert "not a final OEE" in r.message


def test_period_in_progress_with_stale_or_unknown_freshness():
    now = datetime(2026, 10, 1, 10, 0, 0)
    rp = repo(); rp.latest_ts = now - timedelta(hours=2)
    assert oee.get_oee(rp, "M1", W, now=lambda: now).reason_code == "DATA_STALE"
    rp.latest_ts = None
    assert oee.get_oee(rp, "M1", W, now=lambda: now).reason_code == "FRESHNESS_UNDETERMINED"


def test_source_failure_is_error():
    rp = repo(); rp.raise_on.add("time_and_part_count")
    assert oee.get_oee(rp, "M1", W, now=AFTER).status == Status.ERROR
