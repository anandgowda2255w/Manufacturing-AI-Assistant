"""Machine-status provider selection and behaviour (backend level).

MFGAI has no simulated status mode: status comes from FactoryDB's machinerealtime (``database``) or is explicitly
not connected (``disabled``).
"""
import pytest

from backend import machine_status as ms
from factory_data.errors import SourceInvalidConfiguration, SourceNotConfigured
from factory_data.factory import LIVE_MODES, build_live_provider_from_env, live_mode
from factory_data.live_provider import DashboardLiveStatusProvider, UnavailableLiveStatusProvider
from factory_data.results import DataClass, Status
from tests.support.fake_factory_data import make_repo, make_service


def test_default_provider_is_disabled_and_never_returns_a_state():
    assert live_mode({}) == "disabled"
    p = build_live_provider_from_env({})
    assert isinstance(p, UnavailableLiveStatusProvider)
    r = p.read("_FACTORY00001D01M13")
    assert r.status == Status.UNAVAILABLE and r.reason_code == "LIVE_SOURCE_NOT_CONNECTED" and r.data is None


def test_only_database_and_disabled_modes_exist():
    assert LIVE_MODES == ("database", "disabled")


@pytest.mark.parametrize("value", ["live", "mqtt", "SIMULATE"])
def test_unknown_provider_values_are_rejected(value):
    with pytest.raises(SourceInvalidConfiguration):
        live_mode({"MFGAI_LIVE_STATUS": value})


def test_the_removed_simulated_mode_fails_clearly_and_points_to_database():
    with pytest.raises(SourceInvalidConfiguration, match="MFGAI_LIVE_STATUS=database") as exc:
        live_mode({"MFGAI_LIVE_STATUS": "simulated"})
    assert "the database server" in str(exc.value)


def test_database_mode_uses_existing_postgres_dashboard_source():
    from factory_data.dashboard_source import PostgresDashboardSource
    repo = make_repo()
    repo.realtime = {"machine_id": "_FACTORY00001D01M13", "status": "11", "status_duration": 30, "alarm_code": "-1"}
    provider = build_live_provider_from_env({"MFGAI_LIVE_STATUS": "database"}, repo)
    assert isinstance(provider, DashboardLiveStatusProvider)
    assert isinstance(provider.source, PostgresDashboardSource)
    assert provider.source.fetch("_FACTORY00001D01M13").rows


def test_database_mode_without_repository_fails_closed():
    with pytest.raises(SourceNotConfigured):
        build_live_provider_from_env({"MFGAI_LIVE_STATUS": "database"}, None)


def test_database_mode_is_current_only_when_fresh():
    from datetime import datetime, timedelta
    from factory_data.dashboard_source import PostgresDashboardSource
    repo = make_repo()
    repo.realtime = {"machine_id": "_FACTORY00001D01M13", "status": "11", "status_duration": 30, "alarm_code": "-1"}
    now = datetime(2026, 7, 10, 12)
    repo.latest_ts = now - timedelta(seconds=10)
    p = DashboardLiveStatusProvider(PostgresDashboardSource(repo), repo=repo, settings=repo.settings, now=lambda: now)
    r = p.read("_FACTORY00001D01M13")
    assert r.status == Status.SUCCESS and r.data_class == DataClass.CURRENT and r.data["is_current"] is True
    assert "simulated" not in r.data
    repo.latest_ts = now - timedelta(days=3)
    assert p.read("_FACTORY00001D01M13").status == Status.STALE            # old history is never presented as current


def test_replacing_the_provider_does_not_change_the_function_contract():
    """Same service method and same top-level result shape for disabled and database providers."""
    svc = make_service()
    keys = set(svc.machine_status("_FACTORY00001D01M13").to_dict())
    svc.live = UnavailableLiveStatusProvider()
    assert set(svc.machine_status("_FACTORY00001D01M13").to_dict()) == keys
    assert svc.machine_status("_FACTORY00001D01M13").status == Status.UNAVAILABLE


def test_backend_facade_has_no_simulation_controls():
    assert not hasattr(ms, "set_simulated_status") and not hasattr(ms, "simulation_controls_available")
    assert ms.get_machine_status("  ").reason_code == "MACHINE_ID_REQUIRED"
    assert ms.get_machine_status("_FACTORY00001D01M13").status in (Status.SUCCESS, Status.STALE, Status.PARTIAL)


@pytest.mark.real_source
def test_without_a_database_status_is_a_controlled_unavailable_result():
    r = ms.get_machine_status("_FACTORY00001D01M13")
    assert r.status == Status.UNAVAILABLE and r.reason_code == "SOURCE_NOT_CONFIGURED" and r.data is None


@pytest.mark.real_source
def test_statuses_for_many_machines_never_default_to_running():
    out = ms.get_all_machine_statuses(["_FACTORY00001D01M13", "_FACTORY00001D01M16"])
    assert all(r.data is None for r in out.values())
