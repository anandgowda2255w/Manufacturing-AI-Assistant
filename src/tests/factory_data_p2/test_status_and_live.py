from datetime import datetime, timedelta
import pytest
from factory_data.dashboard_source import PostgresDashboardSource
from factory_data.live_provider import DashboardLiveStatusProvider, UnavailableLiveStatusProvider
from factory_data.machine_state import MachineState, map_status_code
from factory_data.machine_status import (get_current_machine_status, get_historical_machine_status,
                                    get_status_breakdown)
from factory_data.results import Status
from factory_data.settings import FactorySettings
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo

NOW = datetime(2026, 10, 14, 10, 0, 0)


@pytest.mark.parametrize("code,state", [("11", MachineState.WORKING), ("12", MachineState.IDLE),
                                        ("13", MachineState.ALARM), ("B", MachineState.OFFLINE),
                                        ("NA", MachineState.UNKNOWN), (None, MachineState.UNKNOWN),
                                        ("", MachineState.UNKNOWN), ("99", MachineState.UNKNOWN),
                                        (11, MachineState.WORKING)])
def test_state_mapping_never_reports_unknown_as_offline(code, state):
    assert map_status_code(code) == state


def test_placeholder_never_returns_a_state():
    r = get_current_machine_status(FakeRepo(), UnavailableLiveStatusProvider(), "M1")
    assert r.status == Status.UNAVAILABLE and r.reason_code == "LIVE_SOURCE_NOT_CONNECTED"
    assert r.data is None and "state" not in (r.data or {})


def _provider(repo):
    return DashboardLiveStatusProvider(PostgresDashboardSource(repo), repo=repo, settings=repo.settings,
                                       now=lambda: NOW)


def test_fresh_realtime_row_is_current_success():
    repo = FakeRepo(); repo.realtime = {"machine_id": "M1", "status": "11", "status_duration": 30, "alarm_code": "NA"}
    repo.latest_ts = NOW - timedelta(seconds=20)
    r = get_current_machine_status(repo, _provider(repo), "M1")
    assert r.status == Status.SUCCESS and r.data["state"] == "WORKING" and r.data["is_current"] is True
    assert r.data["machine_name"] == "Machine M1"


def test_old_history_is_stale_and_state_is_withheld():
    repo = FakeRepo(); repo.realtime = {"machine_id": "M1", "status": "11", "status_duration": 30, "alarm_code": "NA"}
    repo.latest_ts = NOW - timedelta(hours=5)
    r = get_current_machine_status(repo, _provider(repo), "M1")
    assert r.status == Status.STALE and r.data["state"] is None
    assert r.data["last_recorded_state"] == "WORKING" and r.data["is_current"] is False
    assert "not the current state" in r.message


def test_offline_code_b_is_reported_offline_when_fresh():
    repo = FakeRepo(); repo.realtime = {"machine_id": "M1", "status": "B", "status_duration": 5, "alarm_code": "NA"}
    repo.latest_ts = NOW - timedelta(seconds=5)
    assert get_current_machine_status(repo, _provider(repo), "M1").data["state"] == "OFFLINE"


def test_unrecognised_code_is_unknown_not_offline():
    repo = FakeRepo(); repo.realtime = {"machine_id": "M1", "status": "77", "status_duration": 5, "alarm_code": "NA"}
    repo.latest_ts = NOW - timedelta(seconds=5)
    assert get_current_machine_status(repo, _provider(repo), "M1").data["state"] == "UNKNOWN"


def test_no_threshold_configured_means_freshness_undetermined():
    repo = FakeRepo(FactorySettings(frequency_seconds=5, max_diff_part_count=1000))
    repo.realtime = {"machine_id": "M1", "status": "11", "status_duration": 1, "alarm_code": "NA"}
    repo.latest_ts = NOW
    r = get_current_machine_status(repo, _provider(repo), "M1")
    assert r.status == Status.PARTIAL and r.reason_code == "FRESHNESS_THRESHOLD_NOT_CONFIGURED"
    assert r.data["state"] is None


def test_missing_history_timestamp_and_missing_row():
    repo = FakeRepo(); repo.realtime = {"machine_id": "M1", "status": "11", "status_duration": 1, "alarm_code": "NA"}
    assert get_current_machine_status(repo, _provider(repo), "M1").reason_code == "FRESHNESS_UNDETERMINED"
    repo.realtime = None
    missing = get_current_machine_status(repo, _provider(repo), "M1")
    assert missing.status == Status.NO_DATA and missing.reason_code == "NO_CURRENT_OR_HISTORICAL_RECORDS"


def test_missing_current_row_with_history_is_stale_not_current():
    repo = FakeRepo()
    repo.realtime = None
    repo.latest_ts = NOW - timedelta(days=2)
    repo.hist_at = {"timestamp": repo.latest_ts, "status": "11", "original_status": "11"}
    result = get_current_machine_status(repo, _provider(repo), "M1")
    assert result.status == Status.STALE
    assert result.data["last_recorded_state"] == "WORKING"
    assert result.data["is_current"] is False


def test_source_failure_is_error_not_offline():
    repo = FakeRepo(); repo.raise_on.add("realtime_row")
    r = get_current_machine_status(repo, _provider(repo), "M1")
    assert r.status == Status.ERROR and r.reason_code == "SOURCE_READ_FAILED"


def test_unknown_machine_and_blank_id():
    repo = FakeRepo()
    assert get_current_machine_status(repo, _provider(repo), "NOPE").status == Status.INVALID_INPUT
    assert get_current_machine_status(repo, _provider(repo), " ").reason_code == "MACHINE_ID_REQUIRED"


def test_historical_state_is_labelled_historical():
    repo = FakeRepo(); at = datetime(2026, 10, 1, 9, 0, 0)
    repo.hist_at = {"timestamp": at - timedelta(seconds=30), "status": "12", "original_status": "13"}
    r = get_historical_machine_status(repo, "M1", at)
    assert r.status == Status.SUCCESS and r.data["state"] == "IDLE"
    assert r.data["original_status_code"] == "13" and "not the machine's current state" in r.data["note"]


def test_historical_state_too_far_from_requested_time_is_no_data():
    repo = FakeRepo(); at = datetime(2026, 10, 1, 9, 0, 0)
    repo.hist_at = {"timestamp": at - timedelta(hours=3), "status": "11", "original_status": "11"}
    assert get_historical_machine_status(repo, "M1", at).reason_code == "NO_RECORD_NEAR_TIME"
    repo.hist_at = None
    assert get_historical_machine_status(repo, "M1", at).status == Status.NO_DATA


def test_status_breakdown_groups_codes_and_keeps_unrecognised():
    repo = FakeRepo(); repo.by_status = {"11": 100, "12": 50, "B": 10, "77": 5}
    r = get_status_breakdown(repo, "M1", TimeWindow(datetime(2026, 10, 1), datetime(2026, 10, 1, 8)))
    assert r.data["seconds_by_state"] == {"WORKING": 100, "IDLE": 50, "OFFLINE": 10, "UNKNOWN": 5}
    assert r.data["unrecognised_codes"] == {"77": 5}
