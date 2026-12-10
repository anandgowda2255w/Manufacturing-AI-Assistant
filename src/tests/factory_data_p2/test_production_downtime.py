from datetime import date, datetime
import pytest
from factory_data import downtime, production
from factory_data.repository import CounterDiagnostics, DowntimeSetting, TimePartCount
from factory_data.results import Status
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))   # 28800 s


def repo_with_diag(**kw):
    r = FakeRepo(); r.diag = CounterDiagnostics(**{**dict(intervals=32, counted_intervals=32,
        negative_intervals=0, jump_intervals=0, null_intervals=0, sampled_seconds=28800,
        covered_days_missing=()), **kw}); return r


def test_production_success_with_complete_coverage_has_no_warnings():
    r = production.get_production(repo_with_diag(), "M1", W)
    assert r.status == Status.SUCCESS and r.data["part_count"] == 100 and r.warnings == []


def test_valid_zero_production_is_success_not_no_data():
    repo = repo_with_diag(); repo.tpc = TimePartCount("M1", 100, 0, 0, 0)
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.SUCCESS and r.data["part_count"] == 0


def test_no_matching_rows_is_no_data_not_zero():
    repo = repo_with_diag(); repo.tpc = None
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.NO_DATA and r.data is None


def test_missing_counter_readings_is_partial_not_zero():
    repo = repo_with_diag(); repo.tpc = TimePartCount("M1", 100, 0, 0, None)
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.PARTIAL and r.reason_code == "COUNTER_READINGS_MISSING"


def test_counter_reset_and_jump_are_excluded_and_reported():
    r = production.get_production(repo_with_diag(negative_intervals=2, jump_intervals=1, counted_intervals=29), "M1", W)
    assert r.status == Status.SUCCESS
    assert any("decrease/reset" in w for w in r.warnings) and any("jump" in w for w in r.warnings)
    assert r.data["counter_quality"]["excluded_decrease_or_reset"] == 2


def test_gaps_are_reported_and_not_filled_with_zero():
    r = production.get_production(repo_with_diag(sampled_seconds=20000), "M1", W)
    assert any("Recorded coverage is 20000 s of the 28800 s" in w for w in r.warnings)


def test_fractional_yield_is_not_rounded():
    repo = repo_with_diag(); repo.tpc = TimePartCount("M1", 1, 1, 1, 12.5)
    r = production.get_production(repo, "M1", W)
    assert r.data["part_count"] == 12.5 and any("fractional" in w for w in r.warnings)


def test_all_views_missing_with_history_is_unavailable_not_zero():
    repo = repo_with_diag(); repo.missing_view_days = set(W.days())
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "DAILY_VIEW_NOT_MATERIALISED"


def test_all_views_missing_without_history_is_no_data():
    repo = repo_with_diag(); repo.missing_view_days = set(W.days()); repo.history_exists = False
    assert production.get_production(repo, "M1", W).status == Status.NO_DATA


def test_some_views_missing_downgrades_to_partial():
    w = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4))
    repo = repo_with_diag(); repo.missing_view_days = {date(2026, 10, 2)}
    r = production.get_production(repo, "M1", w)
    assert r.status == Status.PARTIAL and r.reason_code == "DAILY_VIEW_MISSING" and not r.is_final


def test_source_failure_and_unknown_machine():
    repo = repo_with_diag(); repo.raise_on.add("time_and_part_count")
    assert production.get_production(repo, "M1", W).status == Status.ERROR
    assert production.get_production(FakeRepo(), "ZZ", W).status == Status.INVALID_INPUT


def test_unsupported_time_calculation_type_is_invalid_input():
    repo = repo_with_diag()
    def boom(m, w): raise ValueError("unsupported timecalculationtype 9")
    repo.time_and_part_count = boom
    assert production.get_production(repo, "M1", W).reason_code == "UNSUPPORTED_MACHINE_CONFIGURATION"


# ---- downtime -----------------------------------------------------------------
def dt_repo():
    r = FakeRepo()
    r.dt_settings = [DowntimeSetting("1", "Tea break", 1), DowntimeSetting("4", "Alarm", 2),
                     DowntimeSetting("999", "Others", 2)]
    r.dt_by_code = {"1": 100, "77": 50, "NA": 20}
    r.status_secs = {"12": 170, "13": 120}
    r.by_status = {"11": 20000, "12": 170, "13": 120, "B": 8510}
    return r


def test_downtime_reason_rollup_into_others_and_alarm_into_code_4():
    r = downtime.get_downtime(dt_repo(), "M1", W)
    assert r.status == Status.SUCCESS
    by = {x["code"]: x["seconds"] for x in r.data["reasons"]}
    assert by == {"4": 120, "1": 100, "999": 70}                 # 77 + NA rolled into Others
    assert r.data["total_downtime_seconds"] == 290 and r.data["idle_seconds"] == 170
    assert r.data["seconds_by_downtime_type"] == {"effective": 100, "general_invalid": 190, "special_invalid": 0}
    assert r.data["sentinel_codes"] == {"NA": 20} and r.data["unmapped_codes"] == {"77": 50, "NA": 20}


def test_codes_without_others_setting_are_reported_as_unattributed():
    repo = dt_repo(); repo.dt_settings = [DowntimeSetting("1", "Tea break", 1)]
    r = downtime.get_downtime(repo, "M1", W)
    assert r.data["unattributed_seconds"] == 70 and any("left out of the reason list" in w for w in r.warnings)
    assert any("reason code '4' is not an enabled" in w for w in r.warnings)


def test_disabled_code_is_treated_as_unmapped():
    repo = dt_repo(); repo.dt_settings = [DowntimeSetting("999", "Others", 2)]   # '1' disabled
    r = downtime.get_downtime(repo, "M1", W)
    assert {x["code"]: x["seconds"] for x in r.data["reasons"]} == {"999": 170}


def test_zero_downtime_is_success_and_no_history_is_no_data():
    repo = dt_repo(); repo.status_secs = {}; repo.dt_by_code = {}
    assert downtime.get_downtime(repo, "M1", W).data["total_downtime_seconds"] == 0
    repo.by_status = {}
    assert downtime.get_downtime(repo, "M1", W).status == Status.NO_DATA


def test_missing_intervals_are_reported_not_counted_as_downtime():
    repo = dt_repo(); repo.by_status = {"11": 1000, "12": 170}
    assert any("Recorded coverage" in w for w in downtime.get_downtime(repo, "M1", W).warnings)


def test_history_type_2_machine_is_noted():
    repo = dt_repo(); repo.machines["M1"] = machine("M1", history_type=2)
    assert any("raw-data" in w for w in downtime.get_downtime(repo, "M1", W).warnings)


def test_missing_daily_views_use_verified_direct_history_path_for_whole_window():
    repo = dt_repo(); repo.missing_view_days = set(W.days())
    repo.direct_dt = {"status_seconds_by_status": {"11": 20000, "12": 170, "13": 120},
                      "downtime_seconds_by_code": {"1": 100, "77": 50, "NA": 20}}
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.SUCCESS and r.is_final
    assert repo.direct_downtime_calls == 1
    assert r.data["idle_seconds"] == 170 and r.data["alarm_seconds"] == 120
    assert {x["code"]: x["seconds"] for x in r.data["reasons"]} == {"4": 120, "1": 100, "999": 70}
    assert any("direct machinerealtimehistory" in warning for warning in r.warnings)
    assert not any("result covers only the periods" in warning for warning in r.warnings)


def test_postgres_source_fallback_days_select_raw_history_downtime_path():
    class SourceFallbackRepo(FakeRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo(); repo.missing_view_days = set(W.days())
    repo.status_seconds_by_status = lambda *_: (_ for _ in ()).throw(
        AssertionError("daily-view SQL must not be used for the source-fallback path"))
    repo.direct_dt = {"status_seconds_by_status": {"12": 125},
                      "downtime_seconds_by_code": {"2": 100}}

    result = downtime.get_downtime(repo, "M1", W)

    assert result.status == Status.SUCCESS
    assert result.data["total_downtime_seconds"] == 125
    assert repo.direct_downtime_calls == 1


def test_partial_missing_daily_views_do_not_mix_daily_and_raw_counts():
    w = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4))
    repo = dt_repo(); repo.missing_view_days = {date(2026, 10, 2)}
    repo.direct_dt = {"status_seconds_by_status": {"12": 300, "13": 60},
                      "downtime_seconds_by_code": {"1": 300}}
    r = downtime.get_downtime(repo, "M1", w)
    assert r.status == Status.SUCCESS and r.data["total_downtime_seconds"] == 360
    assert repo.direct_downtime_calls == 1


def test_missing_views_and_no_history_remain_no_data_without_raw_query():
    repo = dt_repo(); repo.missing_view_days = set(W.days()); repo.history_exists = False
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.NO_DATA and repo.direct_downtime_calls == 0


def test_direct_history_zero_downtime_with_history_is_genuine_zero():
    repo = dt_repo(); repo.missing_view_days = set(W.days())
    repo.direct_dt = {"status_seconds_by_status": {"11": 28800},
                      "downtime_seconds_by_code": {}}
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.SUCCESS and r.data["total_downtime_seconds"] == 0


def test_direct_history_without_enabled_downtime_configuration_keeps_total_and_warns():
    repo = dt_repo(); repo.missing_view_days = set(W.days()); repo.dt_settings = []
    repo.direct_dt = {"status_seconds_by_status": {"12": 50},
                      "downtime_seconds_by_code": {"77": 50}}
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.SUCCESS and r.data["total_downtime_seconds"] == 50
    assert r.data["unattributed_seconds"] == 50 and not r.data["reasons"]
    assert any("left out of the reason list" in warning for warning in r.warnings)


def test_direct_history_source_failure_is_not_reported_as_zero():
    repo = dt_repo(); repo.missing_view_days = set(W.days()); repo.raise_on.add("direct_history_downtime")
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.ERROR and r.data is None


def test_raw_rows_without_usable_status_are_unavailable_not_zero():
    repo = dt_repo(); repo.missing_view_days = set(W.days())
    repo.direct_dt = {"status_seconds_by_status": {}, "downtime_seconds_by_code": {}}
    r = downtime.get_downtime(repo, "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "HISTORY_STATUS_UNAVAILABLE"
