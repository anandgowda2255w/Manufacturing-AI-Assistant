"""get_metric_trend prefetches every (machine, period) window concurrently (analytics/trends.py _prefetch). The payload
must equal the sequential path's. Opt-in, read-only against the real FactoryDB database: MFGAI_RUN_SOURCE_PARITY=1.
Periods end before today: today's live data changes between the two runs."""
import json
import os

import pytest


@pytest.fixture(scope="module")
def real_service():
    if os.environ.get("MFGAI_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set MFGAI_RUN_SOURCE_PARITY=1 to compare against the real FactoryDB database (read-only)")
    from dotenv import dotenv_values
    from factory_data.factory import build_service_from_env
    # tests/conftest.py blanks the app's settings: build the real service from the app's own .env
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    env.setdefault("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "180000")
    return build_service_from_env(env)


def _clear(svc):
    for a in ("_memo_store", "_fp_cache", "_latest", "_first"):
        svc.repo.__dict__.get(a, {}).clear()


@pytest.mark.parametrize("kw,fleet", [
    (dict(metric="oee", start_date="2026-11-01", end_date="2026-11-07", machine_id="_FACTORY00001D01M01"), None),
    (dict(metric="oee", start_date="2026-10-01", end_date="2026-10-31"), 8),                       # daily, 8 machines
    (dict(metric="oee", start_date="2026-10-01", end_date="2026-10-31", granularity="week"), 37),
    (dict(metric="availability", start_date="2026-09-01", end_date="2026-10-31", granularity="month"), 37),
    (dict(metric="setup", start_date="2026-10-20", end_date="2026-10-31"), 6),
])
def test_prefetched_trend_equals_sequential(real_service, monkeypatch, kw, fleet):
    from backend import manufacturing_source
    from analytics import trends
    manufacturing_source.set_service_for_testing(real_service)
    if fleet:
        kw = dict(kw, machine_ids=[m.machine_id for m in real_service.repo.list_machines()][:fleet])
    _clear(real_service)
    fast = trends.get_metric_trend(**kw)
    _clear(real_service)
    monkeypatch.setattr(trends, "_prefetch", lambda svc, *a: svc)
    slow = trends.get_metric_trend(**kw)
    assert fast["status"] == "success"
    assert json.dumps(fast, sort_keys=True, default=str) == json.dumps(slow, sort_keys=True, default=str)
