"""Fleet setup time (prefetched) and order progress (one machine-catalogue read) return exactly the payload of the
previous machine-by-machine path. Read-only against the real FactoryDB database; opt-in: MFGAI_RUN_SOURCE_PARITY=1
(with MFGAI_FACTORY_DSN in src/.env)."""
import json
import os

import pytest

# tests/conftest.py installs a synthetic FactoryDB service before every test unless it is marked real_source
pytestmark = pytest.mark.real_source


@pytest.fixture(scope="module")
def real_env():
    if os.environ.get("MFGAI_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set MFGAI_RUN_SOURCE_PARITY=1 to compare against the real FactoryDB database (read-only)")
    from dotenv import dotenv_values
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    from factory_data.factory import build_repository_from_env, build_service_from_env
    every = {m.machine_id for m in build_repository_from_env(env).list_machines()}
    return env, every, build_service_from_env(env)


@pytest.fixture
def registry(real_env, monkeypatch):
    env, every, service = real_env
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import backend.authorization as auth
    import backend.manufacturing_source as source
    monkeypatch.setattr(auth, "get_authorized_machine_ids", lambda uid: set(every) if uid else set())
    source.set_service_for_testing(service)
    import backend.function_registry as fr
    yield fr, source
    source.reset_for_testing()


def _clear(source):
    repo = source.get_service().repo
    for attr in ("_memo_store", "_fp_cache", "_latest", "_first"):
        repo.__dict__.get(attr, {}).clear()


def _payload(r):
    return json.dumps(r, default=str, sort_keys=True)


def test_fleet_setup_time_with_prefetch_equals_sequential_path(registry, monkeypatch):
    fr, source = registry
    for start, end in (("2026-11-05", "2026-11-11"), ("2026-10-01", "2026-10-31")):
        _clear(source)
        new = fr.get_machine_setup_time(start_date=start, end_date=end, user_id="parity")
        real = fr._prefetch_scope
        fr._prefetch_scope = lambda *a: None
        try:
            _clear(source)
            old = fr.get_machine_setup_time(start_date=start, end_date=end, user_id="parity")
        finally:
            fr._prefetch_scope = real
        assert new.get("status") == "success", new.get("message")
        assert _payload(new) == _payload(old), (start, end)


def test_order_progress_with_one_catalogue_read_equals_per_machine_lookups(registry, monkeypatch):
    fr, source = registry
    from factory_data import orders
    new = fr.get_production_order_progress(latest=True, user_id="parity")
    monkeypatch.setattr(orders, "_unknown_machines",
                        lambda repo, ids: [mid for mid in ids if repo.get_machine(mid) is None])
    old = fr.get_production_order_progress(latest=True, user_id="parity")
    assert new.get("status") == "success"
    assert _payload(new) == _payload(old)
