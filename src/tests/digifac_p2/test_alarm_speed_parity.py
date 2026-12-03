"""Type-1 alarm rows are read per view day, concurrently and with a bounded source read (_alarm_rows_t1). These
tests prove the rows equal the original single-statement union (_alarm_rows_t1_union).

Opt-in, read-only against the real DigiFAC database: set COSMOS_RUN_SOURCE_PARITY=1 (with the app's .env).
"""
import os
from datetime import date, datetime, time, timedelta

import pytest

from digifac.window import TimeWindow


@pytest.fixture(scope="module")
def source():
    if os.environ.get("COSMOS_RUN_SOURCE_PARITY") != "1":
        pytest.skip("set COSMOS_RUN_SOURCE_PARITY=1 to compare against the real DigiFAC database (read-only)")
    from dotenv import dotenv_values
    from digifac.factory import build_repository_from_env
    # tests/conftest.py rewrites the COSMOS_* process environment for unit tests; use the app's own .env instead
    env = {k: v for k, v in dotenv_values(os.path.join(os.path.dirname(__file__), "..", "..", ".env")).items()
           if v is not None}
    env.setdefault("COSMOS_DIGIFAC_STATEMENT_TIMEOUT_MS", "180000")
    repo = build_repository_from_env(env)
    return getattr(repo, "_inner", repo)


def _norm(rows):
    return sorted((str(r[0]), r[1], r[2], int(r[3])) for r in rows)


def test_per_day_alarm_rows_equal_the_single_statement_union(source):
    today = date.today()
    t7 = time(7)
    windows = [
        TimeWindow(datetime.combine(today - timedelta(days=7), t7), datetime.combine(today, t7)),     # 7 plant days
        TimeWindow(datetime.combine(today - timedelta(days=31), time()), datetime.combine(today - timedelta(days=1), time())),
        TimeWindow(datetime.combine(today - timedelta(days=3), t7), datetime.now().replace(microsecond=0)),
    ]
    by_id = {m.machine_id: m for m in source.list_machines()}
    machines = [mid for mid in ("_DIGIFAC00001D01M01", "_DIGIFAC00001D01M12", "_DIGIFAC00001D01M05") if mid in by_id]
    assert machines
    compared = 0
    for mid in machines:
        if by_id[mid].history_type != 1:
            continue
        for w in windows:
            new = source._alarm_rows_t1(mid, w)
            old = source._alarm_rows_t1_union(mid, w)
            assert _norm(new) == _norm(old), (mid, w)
            assert [r[1] for r in new] == sorted(r[1] for r in new)                     # ordered by starttime
            compared += len(old)
    assert compared > 0
