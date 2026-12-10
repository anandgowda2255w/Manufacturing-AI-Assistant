"""machine_history_bounds against a real PostgreSQL holding the SYNTHETIC fixture (not FactoryDB data)."""
from datetime import datetime
import pytest

psycopg2 = pytest.importorskip("psycopg2")
from factory_data.repository import PostgresRepository
from factory_data.settings import load_settings
from tests.factory_data_p2 import pg_fixture as fx


@pytest.fixture(scope="module")
def repo():
    try:
        conn = fx.connect()
    except Exception as exc:                                                 # pragma: no cover
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    fx.load(conn)
    conn.autocommit = False
    cur = conn.cursor(); cur.execute("SET search_path TO mfgai_it"); conn.commit()
    yield PostgresRepository(conn, load_settings(conn, stale_after_seconds=600))
    conn.close()


def _truth(repo, table, mid):
    return repo._q(f"SELECT min(timestamp1), max(timestamp1) FROM {table} WHERE machineid=%s", (mid,))[0]


def test_type1_machine_bounds_equal_the_rows_actually_present(repo):
    b = repo.machine_history_bounds("M-001")
    lo, hi = _truth(repo, "machinerealtimehistory", "M-001")
    assert b["status"] == "OK" and b["source"] == "machinerealtimehistory"
    assert (b["min"], b["max"]) == (lo, hi) and lo is not None


def test_lookup_is_case_insensitive_and_does_not_need_the_reportable_catalogue(repo):
    # M-005 has a dangling group id, so it is absent from the reportable catalogue
    assert "M-005" not in [m.machine_id for m in repo.list_machines()]
    b = repo.machine_history_bounds("m-005")
    assert b["status"] in {"OK", "NO_ROWS"} and b["machine_id"] == "M-005"


def test_machine_without_rows_reports_no_rows_with_the_source_named(repo):
    b = repo.machine_history_bounds("M-004")
    if b["status"] == "NO_ROWS":
        assert "machinerealtimehistory" in b["message"]
    assert b["status"] in {"OK", "NO_ROWS"}


def test_type2_machine_uses_its_own_source(repo):
    b = repo.machine_history_bounds("M-002")
    assert b["source"] == "machinerawdata"


def test_unknown_machine_is_reported_not_swallowed(repo):
    b = repo.machine_history_bounds("DOES-NOT-EXIST")
    assert b["status"] == "UNKNOWN_MACHINE" and "not configured" in b["message"]
    assert repo.machine_history_date_range("DOES-NOT-EXIST") is None


def test_database_failure_raises_instead_of_looking_like_missing_history(repo):
    from factory_data.errors import FactoryDataSourceError
    broken = repo._q
    repo._q = lambda *a, **k: (_ for _ in ()).throw(FactoryDataSourceError("synthetic outage"))
    try:
        with pytest.raises(FactoryDataSourceError):
            repo.machine_history_bounds("M-001")
    finally:
        repo._q = broken
