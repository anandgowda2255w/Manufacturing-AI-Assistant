"""Day 7: cross-feature filtering and the structured-result contract across all nine features."""
from datetime import date, datetime
import pytest
from factory_data.live_provider import UnavailableLiveStatusProvider
from factory_data.repository import DowntimeSetting, TimePartCount
from factory_data.results import Result, Status
from factory_data.service import ManufacturingService
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
NOW = lambda: datetime(2026, 10, 5)


def svc(repo=None):
    r = repo or FakeRepo()
    r.machines["M2"] = machine("M2")
    r.dt_settings = [DowntimeSetting("999", "Others", 2)]
    r.shift_rows_data = [{"slno": 1, "name": "A", "start": datetime(2000, 1, 1, 6), "end": datetime(2000, 1, 1, 14), "total_hours": 8},
                         {"slno": 2, "name": "B", "start": datetime(2000, 1, 1, 14), "end": datetime(2000, 1, 1, 22), "total_hours": 8}]
    return ManufacturingService(r, UnavailableLiveStatusProvider(), now=NOW)


def test_machine_must_be_named_or_all_requested_explicitly():
    s = svc()
    assert s.production([], W).reason_code == "MACHINE_REQUIRED"
    assert s.production(None, W).status == Status.INVALID_INPUT
    assert s.production(None, W, all_machines=True).data["status_by_machine"].keys() == {"M1", "M2"}


def test_duplicate_machine_ids_are_collapsed_and_single_machine_returns_plain_result():
    r = svc().production(["M1", " M1 ", "M1"], W)
    assert r.data["machine_id"] == "M1"


def test_plant_total_only_sums_successful_machines_and_says_so():
    s = svc(); s.repo.machines["M3"] = machine("M3")
    orig = s.repo.time_and_part_count
    s.repo.time_and_part_count = lambda m, w: None if m.machine_id == "M3" else orig(m, w)
    r = s.production(["M1", "M2", "M3"], W, by_program=False)
    assert r.status == Status.PARTIAL and r.reason_code == "MACHINE_RESULTS_MIXED"
    assert r.data["plant"]["total_part_count"] == 200 and r.data["plant"]["complete"] is False
    assert r.data["status_by_machine"]["M3"] == "NO_DATA" and any("only the machines that succeeded" in w for w in r.warnings)


def test_all_machines_no_data_and_all_invalid():
    s = svc(); s.repo.tpc = None
    assert s.production(["M1", "M2"], W).status == Status.NO_DATA
    assert s.production(["X", "Y"], W).status == Status.INVALID_INPUT


def test_no_filter_state_leaks_between_requests():
    s = svc()
    s.production(["M1"], W)
    assert s.production([], W).status == Status.INVALID_INPUT          # nothing carried over


def test_machine_status_modes():
    s = svc()
    assert s.machine_status("M1").reason_code == "LIVE_SOURCE_NOT_CONNECTED"
    assert s.machine_status("M1", mode="historical").reason_code == "TIME_REQUIRED"
    assert s.machine_status("M1", mode="bogus").reason_code == "INVALID_MODE"
    assert s.machine_status("M1", mode="historical", window=W).status == Status.SUCCESS


# ---- structured-result contract: one call per feature -----------------------------------
FEATURES = {
    "machine_status_current": lambda s: s.machine_status("M1"),
    "production": lambda s: s.production(["M1"], W),
    "oee": lambda s: s.oee(["M1"], W),
    "utilisation": lambda s: s.utilisation(["M1"], W),
    "downtime": lambda s: s.downtime(["M1"], W),
    "shift_comparison": lambda s: s.shift_comparison("M1", date(2026, 10, 1)),
    "setup_time": lambda s: s.setup_time(["M1"], W),
    "alarm_history": lambda s: s.alarm_history(["M1"], W),
    "rejections": lambda s: s.rejections(["M1"], W),
    "production_orders": lambda s: s.production_orders(order="1"),
}


@pytest.mark.parametrize("name", sorted(FEATURES))
def test_every_feature_returns_a_structured_result(name):
    r = FEATURES[name](svc())
    assert isinstance(r, Result) and isinstance(r.status, Status)
    d = r.to_dict()
    assert set(d) == {"status", "reason_code", "message", "data_class", "is_final", "source", "window", "warnings", "data"}
    legacy = r.to_legacy_envelope()
    assert legacy["status"] == ("success" if r.status == Status.SUCCESS else "error") and legacy["state"] == r.status.value


def test_zero_no_data_invalid_unavailable_and_failure_are_all_distinguishable():
    s = svc()
    s.repo.tpc = TimePartCount("M1", 100, 0, 0, 0)
    zero = s.production(["M1"], W)
    s.repo.tpc = None
    none = s.production(["M1"], W)
    invalid = s.production(["NOPE"], W)
    unavailable = s.machine_status("M1")
    s.repo.tpc = TimePartCount("M1", 1, 1, 1, 1); s.repo.raise_on.add("time_and_part_count")
    failure = s.production(["M1"], W)
    assert [zero.status, none.status, invalid.status, unavailable.status, failure.status] == \
        [Status.SUCCESS, Status.NO_DATA, Status.INVALID_INPUT, Status.UNAVAILABLE, Status.ERROR]
    assert zero.data["part_count"] == 0 and none.data is None


def test_service_never_leaks_exception_text_or_credentials():
    s = svc(); s.repo.raise_on.add("time_and_part_count")
    r = s.production(["M1"], W)
    assert "simulated source failure" not in r.message and r.message.endswith("RuntimeError")


def test_oee_plant_average_follows_factory_data_rule_and_flags_incomplete():
    from factory_data.repository import SopRow
    s = svc(); s.repo.sop = [SopRow("P", "A", "W", "1M", 100, 1.0)]
    r = s.oee(["M1", "M2"], W)
    p = r.data["plant"]
    assert "shiftwiseaverage" in p["rule"] and p["complete"] is True
    oees = [m["data"]["oee_pct"] for m in r.data["machines"].values()]
    assert p["average_oee_pct"] == round(sum(oees) / len(oees), 2)
