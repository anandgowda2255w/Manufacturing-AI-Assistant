"""record_period date semantics for production-output records, against a real PostgreSQL (SYNTHETIC rows).

The tables are created in the explicitly named test database only and removed afterwards.
"""
from datetime import datetime, date
import pytest

psycopg2 = pytest.importorskip("psycopg2")
from factory_data.repository import PostgresRepository
from factory_data.settings import load_settings
from tests.factory_data_p2 import pg_fixture as fx

DDL = """
CREATE TABLE public.workcentre(code text, machinename text, description text, type1 text, machineid text);
CREATE TABLE public.productionoutfile(pocode serial PRIMARY KEY, picode int, sctplandate date, sctworkcentercode text,
  sctstatus int, sctstartexecution timestamp, sctfinishexecution timestamp, sctpartoutputproductionqty numeric,
  sctrejectionqty numeric);
"""


@pytest.fixture(scope="module")
def repo():
    try:
        conn = fx.connect()
    except Exception as exc:                                                 # pragma: no cover
        pytest.skip(f"PostgreSQL not reachable: {exc}")
    fx.load(conn)
    cur = conn.cursor()
    cur.execute("SELECT current_database()")
    assert "test" in cur.fetchone()[0].lower()
    cur.execute("DROP TABLE IF EXISTS public.productionoutfile; DROP TABLE IF EXISTS public.workcentre;")
    cur.execute(DDL)
    cur.execute("INSERT INTO public.workcentre VALUES ('WC1','HMC-2','d','t','MX-1'),('WC2','VC-38','d','t','MX-2')")
    rows = [  # qty identifies the row: (plan, start, finish, wc)
        (1, date(2025, 9, 1), datetime(2025, 9, 23, 0, 0), None, "WC1"),            # start on first day -> in
        (2, date(2025, 9, 1), datetime(2025, 10, 28, 23, 59, 59), None, "WC1"),     # last second of end day -> in
        (3, date(2025, 9, 1), datetime(2025, 10, 29, 0, 0), None, "WC1"),           # next midnight -> out
        (4, date(2025, 10, 1), None, datetime(2025, 10, 2, 8), "WC1"),              # finish only -> in
        (5, date(2025, 10, 5), None, None, "WC1"),                                   # plan date only -> in
        (6, date(2025, 11, 5), None, None, "WC1"),                                   # plan date only, outside -> out
        (7, None, None, None, "WC1"),                                                # undated -> never matches
        (8, date(2025, 9, 1), datetime(2025, 9, 30, 10), None, "WC2"),              # other machine -> out
        (9, date(2025, 10, 10), datetime(2025, 8, 1, 6), None, "WC1"),              # started before window, planned inside -> out
    ]
    for qty, plan, start, finish, wc in rows:
        cur.execute("INSERT INTO public.productionoutfile(picode,sctplandate,sctworkcentercode,sctstatus,sctstartexecution,"
                    "sctfinishexecution,sctpartoutputproductionqty,sctrejectionqty) VALUES (1,%s,%s,1,%s,%s,%s,0)",
                    (plan, wc, start, finish, qty))
    conn.commit()
    cur.execute("SET search_path TO mfgai_it"); conn.commit()
    conn.autocommit = False
    yield PostgresRepository(conn, load_settings(conn, stale_after_seconds=600))
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS public.productionoutfile; DROP TABLE IF EXISTS public.workcentre;")
    conn.commit(); conn.close()


def _qty(repo, basis, machines=("MX-1",), start="2025-09-23", end="2025-10-28"):
    rows = repo.production_output_rows({"machine_ids": list(machines), "start_date": start, "end_date": end,
                                        "date_basis": basis, "limit": 100})
    return sorted(int(r["sctpartoutputproductionqty"]) for r in rows)


def test_record_period_uses_execution_start_then_finish_then_plan_date_with_day_boundaries(repo):
    assert _qty(repo, "record_period") == [1, 2, 4, 5]


def test_explicit_axes_are_unchanged(repo):
    assert _qty(repo, "execution_start") == [1, 2]
    assert _qty(repo, "execution_finish") == [4]
    assert _qty(repo, "planned_date") == [4, 5, 9]                              # plan dates inside the window


def test_machine_scope_is_applied(repo):
    assert _qty(repo, "record_period", machines=("MX-2",)) == [8]
    assert _qty(repo, "record_period", machines=("MX-1", "MX-2")) == [1, 2, 4, 5, 8]
