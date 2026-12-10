"""Corrections found while reviewing the calculations against the FactoryDB source."""
from datetime import datetime

import pytest
from factory_data import oee, production
from factory_data.errors import SourceUnreachable
from factory_data.repository import TimePartCount
from factory_data.results import Status
from factory_data.service import ManufacturingService
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
AFTER = lambda: datetime(2026, 10, 2, 9)


@pytest.mark.parametrize("raw,expected", [(20.5, 20), (21.5, 22), (22.5, 22), (0.5, 0), (1.5, 2), (19.4, 19), (19.6, 20)])
def test_oee_inputs_are_rounded_half_to_even_like_convert_toint64(raw, expected):
    repo = FakeRepo()
    repo.tpc = TimePartCount("M1", raw, raw, raw, raw)
    d = oee.get_oee(repo, "M1", W, now=AFTER).data
    assert d["inputs_seconds"]["PT"] == expected and d["inputs_seconds"]["CT"] == expected
    assert d["inputs_seconds"]["OT"] == expected and d["part_count_total"] == expected


def test_production_feature_does_not_round_but_flags_fractional_counts():
    repo = FakeRepo()
    repo.tpc = TimePartCount("M1", 1, 1, 1, 12.5)
    r = production.get_production(repo, "M1", W)
    assert r.data["part_count"] == 12.5 and any("fractional" in w for w in r.warnings)


def test_period_crossing_midnight_carries_the_double_count_warning():
    repo = FakeRepo()
    one_day = production.get_production(repo, "M1", W)
    two_days = production.get_production(repo, "M1", TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4)))
    assert not any("midnight" in w for w in one_day.warnings)
    assert any("exactly at the next midnight" in w for w in two_days.warnings)


def test_service_uses_the_database_server_clock_by_default():
    repo = FakeRepo()
    repo.now_value = datetime(2026, 10, 1, 10, 0, 0)               # the DB server says it is 10:00 on 1 Oct
    repo.latest_ts = datetime(2026, 10, 1, 9, 59, 40)
    svc = ManufacturingService(repo)
    r = svc.oee(["M1"], W)
    assert r.status == Status.PARTIAL and r.reason_code == "PERIOD_IN_PROGRESS" and not r.is_final
    repo.now_value = datetime(2026, 10, 3)                          # later -> the same period is complete
    assert svc.oee(["M1"], W).status == Status.SUCCESS


def test_disabled_machines_are_not_in_the_catalogue_but_can_be_inspected():
    repo = FakeRepo()
    repo.machines["OFF"] = machine("OFF", enabled=False)
    assert [m.machine_id for m in repo.list_machines()] == ["M1"]
    assert {m.machine_id for m in repo.list_machines(include_disabled=True)} == {"M1", "OFF"}
    svc = ManufacturingService(repo)
    assert svc.resolve_machines(None, all_machines=True).data["machine_ids"] == ["M1"]


def test_a_source_error_after_startup_is_a_controlled_result_not_an_exception():
    repo = FakeRepo()

    def boom(*a, **k):
        raise SourceUnreachable()
    repo.get_machine = boom
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.ERROR and r.reason_code == "SERVER_UNREACHABLE"
    assert "network" in r.message


def test_adapter_translates_mid_request_source_errors_to_a_controlled_envelope():
    from analytics import analytics_engine as ae
    from backend.manufacturing_source import get_service
    repo = get_service().repo
    repo.list_machines = lambda include_disabled=False: (_ for _ in ()).throw(SourceUnreachable())
    r = ae.calculate_oee("_FACTORY00001D01M13", "2026-04-01", "2026-04-02")
    assert r["status"] == "error" and r["state"] == "UNAVAILABLE" and r["reason_code"] == "SERVER_UNREACHABLE"
    with pytest.raises(SourceUnreachable):
        ae.get_all_machines()


def test_all_machine_results_warn_about_machines_factory_data_reports_hide():
    repo = FakeRepo()
    repo.excluded_enabled_machines = lambda: ["M9"]
    repo.machines["M2"] = machine("M2")
    r = ManufacturingService(repo).production(None, W, all_machines=True)
    assert any("M9" in w and "group, category, in-charge and brand" in w for w in r.warnings)
