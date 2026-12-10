"""Production summaries: shifts that end on the open (current) day are stored once final (fingerprint in the key)
and stored shift rows are cached in process. The payload must equal the fully live calculation.

Opt-in, read-only against FactoryDB (it may INSERT finished open-day shifts into mfgai_app.agg_shift_production, as
the app itself does): MFGAI_RUN_SOURCE_PARITY=1 with MFGAI_FACTORY_DSN / MFGAI_APP_DSN configured in src/.env.
"""
import json
import os
from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.real_source


@pytest.fixture(scope="module")
def real_env():
    if os.environ.get("MFGAI_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set MFGAI_RUN_SOURCE_PARITY=1 to compare against the real FactoryDB database")
    from dotenv import dotenv_values
    # tests/conftest.py rewrites the MFGAI_* environment and installs a synthetic service; use the app's own .env
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    from factory_data.factory import build_repository_from_env, build_service_from_env
    machines = sorted(m.machine_id for m in build_repository_from_env(env).list_machines())
    return env, machines, build_service_from_env(env)


@pytest.fixture
def harness(real_env, monkeypatch):
    env, machines, service = real_env
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import backend.authorization as auth
    import backend.manufacturing_source as source
    monkeypatch.setattr(auth, "get_authorized_machine_ids", lambda uid: set(machines) if uid else set())
    source.set_service_for_testing(service)
    from backend.function_registry import FUNCTION_REGISTRY
    yield FUNCTION_REGISTRY, service, machines
    source.reset_for_testing()


def _strip(payload):
    """Each machine's newest LIVE sample time moves between any two runs; everything else must be identical."""
    for m in ((payload.get("data") or {}).get("machines") or []):
        (m.get("coverage") or {}).pop("recorded_last_timestamp", None)
    return json.dumps(payload, default=str, sort_keys=True)


@pytest.mark.parametrize("days_back,length", [(7, 7), (1, 1)])
def test_stored_open_day_shifts_equal_live(harness, monkeypatch, days_back, length):
    from factory_data import aggregates as ag
    registry, svc, machines = harness
    end = date.today() - timedelta(days=1)                       # last closed day: its last shifts end today
    start = end - timedelta(days=length - 1)
    live = {"on": False}
    original = ag.PgAggregateStore.get_shifts

    def get_shifts(self, mid, windows, key):
        return {} if live["on"] and ":open:" in key else original(self, mid, windows, key)
    monkeypatch.setattr(ag.PgAggregateStore, "get_shifts", get_shifts)

    def run():
        for a in ("_memo_store", "_fp_cache", "_latest", "_first"):
            svc.repo.__dict__.get(a, {}).clear()
        return _strip(registry["get_plant_production_summary"](
            start_date=start.isoformat(), end_date=end.isoformat(), machine_ids=machines, user_id="parity"))
    live["on"] = True
    expected = run()
    live["on"] = False
    run()                                                         # stores the finished open-day shifts
    assert run() == expected                                      # read back from the store / cache
