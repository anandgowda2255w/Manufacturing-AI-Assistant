"""Compare/rank speed-ups must not change results.

- production_screen.calculate runs machines concurrently (_machine_parts) and merges them in machine order;
- comparisons/rankings read coverage inputs concurrently up front (_coverage_prefetched).

The unit test always runs (fake per-machine parts). The real-data test is opt-in (MFGAI_RUN_SOURCE_PARITY=1, with
the app's .env): it runs each case with concurrency off (MFGAI_PARALLEL_QUERIES=1 - the original one-machine-after-
another order) and on, and compares the complete payloads. Read-only against FactoryDB (mfgai_app shift rows may be
stored, exactly as the sequential path stores them). Closed periods only.
"""
import json
import os

import pytest

from factory_data import production_screen as ps


def test_machine_parts_keep_machine_order_and_first_error(monkeypatch):
    calls = []

    def part(mid, repo):
        calls.append(mid)
        if mid == "M3":
            raise RuntimeError("boom")
        return {"mid": mid}

    monkeypatch.setattr(ps, "_worker_repo_factory", lambda repo: None)       # sequential fallback
    out = []
    with pytest.raises(RuntimeError):
        for mid, p in ps._machine_parts(object(), ["M1", "M2", "M3", "M4"], part):
            out.append(mid)
    assert out == ["M1", "M2"] and calls == ["M1", "M2", "M3"]

    # concurrent: every machine runs, results come back in order, the first failing machine (in order) raises
    class W:
        _inner = type("I", (), {"_conn": type("C", (), {"close": lambda self: None})()})()
    monkeypatch.setattr(ps, "_worker_repo_factory", lambda repo: (lambda: W()))
    monkeypatch.setattr(ps, "_merge_memos", lambda repo, w: None)
    out = []
    with pytest.raises(RuntimeError):
        for mid, p in ps._machine_parts(object(), ["M1", "M2", "M3", "M4"], part):
            out.append((mid, p["mid"]))
    assert out == [("M1", "M1"), ("M2", "M2")]
    ok = list(ps._machine_parts(object(), ["M4", "M1", "M2"], part))
    assert [m for m, _ in ok] == ["M4", "M1", "M2"] and all(m == p["mid"] for m, p in ok)


@pytest.fixture(scope="module")
def app():
    if os.environ.get("MFGAI_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set MFGAI_RUN_SOURCE_PARITY=1 to compare against the real FactoryDB database")
    from dotenv import dotenv_values
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    saved = dict(os.environ)
    env.setdefault("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "180000")
    os.environ.update(env)
    import backend.manufacturing_source as ms
    from factory_data.factory import build_service_from_env
    previous = ms._service                                  # tests/conftest.py installs a fake service
    real_service = build_service_from_env(env)
    ms.set_service_for_testing(real_service)
    all_ids = {m.machine_id for m in real_service.repo.list_machines()}
    import backend.authorization as auth
    real = auth.get_authorized_machine_ids
    auth.get_authorized_machine_ids = lambda uid: set(all_ids) if uid else set()
    yield all_ids, real_service
    auth.get_authorized_machine_ids = real
    ms.set_service_for_testing(previous)
    os.environ.clear()
    os.environ.update(saved)


def _run(fn, parallel, service):
    import backend.manufacturing_source as ms
    from analytics import analytics_engine as ae
    ms.set_service_for_testing(service)          # tests/conftest.py's autouse fixture installs a fake per test
    os.environ["MFGAI_PARALLEL_QUERIES"] = "4" if parallel else "1"
    repo = ae.get_service().repo
    for name in ("_memo_store", "_fp_cache", "_latest", "_first"):
        repo.__dict__.get(name, {}).clear()
    return _without_live(json.loads(json.dumps(fn(), default=str, sort_keys=True)))


def _without_live(x):
    """Drop each machine's newest-sample timestamp: it is live (new samples arrive during the test), not a result."""
    if isinstance(x, dict):
        return {k: _without_live(v) for k, v in x.items() if k != "recorded_last_timestamp"}
    if isinstance(x, list):
        return [_without_live(v) for v in x]
    return x


@pytest.mark.parametrize("case", ["production_fleet", "compare_fleet", "compare_two", "rank_oee", "rank_downtime"])
def test_concurrent_results_equal_sequential(app, case):
    from analytics import analytics_engine as ae
    ids, service = app
    m1, m12 = "_FACTORY00001D01M01", "_FACTORY00001D01M12"
    fn = {
        "production_fleet": lambda: ps.calculate("parity", sorted(ids), "2026-11-05", "2026-11-11"),
        "compare_fleet": lambda: ae.compare_machine_analytics(start_date="2026-11-05", end_date="2026-11-11",
                                                              user_id="parity"),
        "compare_two": lambda: ae.compare_machine_analytics(machine_ids=[m1, m12], start_date="2026-11-05",
                                                            end_date="2026-11-11", user_id="parity"),
        "rank_oee": lambda: ae.rank_machines_by_metric("oee", start_date="2026-11-05", end_date="2026-11-11",
                                                       user_id="parity"),
        "rank_downtime": lambda: ae.rank_machines_by_metric("downtime", start_date="2026-10-01",
                                                            end_date="2026-10-31", user_id="parity"),
    }[case]
    concurrent, sequential = _run(fn, True, service), _run(fn, False, service)
    assert concurrent.get("status") in ("success", "partial"), concurrent.get("message")   # real data, not an error
    assert concurrent == sequential
