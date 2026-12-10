from datetime import datetime
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import authorization
from backend.p2_routes import router
from backend.rest_auth import require_principal
from backend.security import Principal
from factory_data.results import DataClass, Result


class FakeService:
    def __init__(self):
        self.repo = SimpleNamespace(list_machines=lambda: [SimpleNamespace(machine_id="M-1")])
        self.called = None
        self.result = None

    def production(self, machine_ids, window, *, all_machines=False, **kwargs):
        self.called = (machine_ids, window, all_machines)
        return self.result or Result.success({"part_count": 12}, source="test", window=(window.start, window.end))

    def machine_status(self, machine_id, **kwargs):
        self.called = (machine_id, kwargs)
        return Result.success({"machine_id": machine_id}, source="test", data_class=DataClass.CURRENT)


def make_client(monkeypatch, provider=None, *, authenticated=True):
    from backend import p2_routes, rest_auth
    service = FakeService()
    monkeypatch.setattr(p2_routes, "get_service", lambda: service)
    monkeypatch.setattr(rest_auth, "get_service", lambda: service)
    authorization.configure_permission_provider_for_testing(provider)
    app = FastAPI()
    app.include_router(router)
    if authenticated:
        app.dependency_overrides[require_principal] = lambda: Principal("user", 8, "test-user", "operator")
    return TestClient(app), service


def test_production_route_calls_deterministic_service(monkeypatch):
    client, service = make_client(monkeypatch, lambda user_id: {"M-1"})
    response = client.post("/v1/factory/production", json={
        "machine_ids": ["M-1"], "start_date": "2026-10-01", "end_date": "2026-10-02"
    })
    assert response.status_code == 200
    assert response.json()["data"] == {"part_count": 12}
    assert service.called[0] == ["M-1"]
    assert service.called[1].end == datetime(2026, 10, 3)


def test_invalid_period_is_rejected_before_calculation(monkeypatch):
    client, service = make_client(monkeypatch, lambda user_id: {"M-1"})
    response = client.post("/v1/factory/production", json={
        "machine_ids": ["M-1"], "start_date": "2026-10-03", "end_date": "2026-10-02"
    })
    assert response.status_code == 422
    assert service.called is None


def test_machine_access_denies_when_factory_data_mapping_is_not_configured(monkeypatch):
    client, service = make_client(monkeypatch)
    response = client.get("/v1/factory/machine-status/M-1")
    assert response.status_code == 404
    assert service.called is None


def test_unauthenticated_request_is_rejected_before_service_access(monkeypatch):
    client, service = make_client(monkeypatch, authenticated=False)
    response = client.get("/v1/factory/machine-status/M-1")
    assert response.status_code == 401
    assert service.called is None


def test_permission_provider_failure_denies_machine_access(monkeypatch):
    def unavailable(_user_id):
        raise RuntimeError("permission backend unavailable")
    client, service = make_client(monkeypatch, unavailable)
    response = client.get("/v1/factory/machine-status/M-1")
    assert response.status_code == 404
    assert service.called is None


def test_plant_request_passes_only_the_authorized_machine_scope(monkeypatch):
    client, service = make_client(monkeypatch, lambda _user_id: {"M-1"})
    response = client.post("/v1/factory/production", json={
        "all_machines": True, "start_date": "2026-10-01", "end_date": "2026-10-02"
    })
    assert response.status_code == 200
    assert service.called[0] == ["M-1"]
    assert service.called[2] is False


def test_valid_zero_and_no_data_remain_distinct(monkeypatch):
    client, service = make_client(monkeypatch, lambda _user_id: {"M-1"})
    service.result = Result.success({"part_count": 0}, source="test")
    zero = client.post("/v1/factory/production", json={
        "machine_ids": ["M-1"], "start_date": "2026-10-01", "end_date": "2026-10-01"
    })
    assert zero.status_code == 200 and zero.json()["status"] == "SUCCESS"
    assert zero.json()["data"] == {"part_count": 0}

    service.result = Result.no_data("No matching rows.", source="test")
    no_data = client.post("/v1/factory/production", json={
        "machine_ids": ["M-1"], "start_date": "2026-10-01", "end_date": "2026-10-01"
    })
    assert no_data.status_code == 200 and no_data.json()["status"] == "NO_DATA"
    assert no_data.json()["data"] is None


def test_database_failure_is_a_controlled_503(monkeypatch):
    from backend.manufacturing_source import ManufacturingSourceUnavailable

    client, service = make_client(monkeypatch, lambda _user_id: {"M-1"})
    def fail(*args, **kwargs):
        raise ManufacturingSourceUnavailable("test source unavailable")
    service.production = fail
    response = client.post("/v1/factory/production", json={
        "machine_ids": ["M-1"], "start_date": "2026-10-01", "end_date": "2026-10-01"
    })
    assert response.status_code == 503
    assert response.json()["detail"] == "test source unavailable"
    assert "password" not in response.text.lower()
