"""Regression tests for the "daily report views have not been created" gate.

Confirmed defect: ``existing_views`` resolves a view through the connection's search_path (``to_regclass``), so a
view that DOES exist in another schema was reported as "not created" - the wrong cause. FactoryDB's own check is
``pg_matviews`` by name (CalculateOee / DBConnection.CheckforMaterializedViewExists). The gate now says which of
three conditions applies: no history, view missing, or view present in a schema the connection cannot read.

Part 1 uses an in-memory test double (unit). Part 2 runs against a real, isolated PostgreSQL
(MFGAI_TEST_PG_DSN / MFGAI_TEST_PG_DATABASE) and is skipped otherwise - never counted as a pass.
"""
from datetime import date, datetime

import pytest

from factory_data import common, machine_status, production
from factory_data.results import Status
from factory_data.window import TimeWindow, view_name
from tests.factory_data_p2.fake_repo import FakeRepo

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))


class LocatingRepo(FakeRepo):
    """FakeRepo that also knows where hidden views live (test double for PostgresRepository.view_locations)."""
    def __init__(self, elsewhere=None):
        super().__init__()
        self.elsewhere = elsewhere or {}
        self.missing_view_days = set(W.days())

    def view_locations(self, machine_id, days):
        return {d: self.elsewhere[d] for d in days if d in self.elsewhere}


# ---------------------------------------------------------------- unit / test-double ------------------------------
def test_view_in_unreadable_schema_is_reported_as_schema_mismatch_not_as_missing():
    repo = LocatingRepo({date(2026, 10, 1): ["plant_x"]})
    r = production.get_production(repo, "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "DAILY_VIEW_SCHEMA_MISMATCH"
    assert "plant_x" in r.message and "2026-10-01" in r.message and not r.data


def test_view_missing_everywhere_stays_not_materialised_and_names_the_dates():
    r = production.get_production(LocatingRepo(), "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "DAILY_VIEW_NOT_MATERIALISED"
    assert "have not been created for: 2026-10-01" in r.message and not r.data


def test_no_history_is_no_data_even_if_a_hidden_view_exists():
    repo = LocatingRepo({date(2026, 10, 1): ["plant_x"]}); repo.history_exists = False
    assert production.get_production(repo, "M1", W).status == Status.NO_DATA


def test_failure_while_locating_views_still_fails_explicitly_not_as_success():
    class Broken(LocatingRepo):
        def view_locations(self, *a):
            raise RuntimeError("catalog unreadable")
    r = production.get_production(Broken(), "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "DAILY_VIEW_LOCATION_UNAVAILABLE" and not r.data


def test_repository_without_view_locations_keeps_previous_behaviour():
    class LegacyRepo:
        def __init__(self, repo):
            self._repo = repo

        def __getattr__(self, name):
            if name == "view_locations":
                raise AttributeError(name)
            return getattr(self._repo, name)

    fake_repo = FakeRepo(); fake_repo.missing_view_days = set(W.days())
    repo = LegacyRepo(fake_repo)
    assert not hasattr(repo, "view_locations")
    r = production.get_production(repo, "M1", W)
    assert r.reason_code == "DAILY_VIEW_LOCATION_UNAVAILABLE"


def test_database_failure_while_checking_views_is_an_error_never_a_zero():
    class Failing(FakeRepo):
        def existing_views(self, *a):
            raise RuntimeError("permission denied for view")
    r = production.get_production(Failing(), "M1", W)
    assert r.status == Status.ERROR and not r.data


def test_status_breakdown_uses_the_same_explanation():
    repo = LocatingRepo({date(2026, 10, 1): ["plant_x"]})
    r = machine_status.get_status_breakdown(repo, "M1", W)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "DAILY_VIEW_SCHEMA_MISMATCH"


def test_partially_missing_views_remain_partial_with_coverage_stated():
    repo = FakeRepo(); w = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4))
    repo.missing_view_days = {date(2026, 10, 2)}
    r = production.get_production(repo, "M1", w)
    assert r.status == Status.PARTIAL and r.reason_code == "DAILY_VIEW_MISSING" and not r.is_final
    assert any("2026-10-02" in x for x in r.warnings)


def test_large_missing_view_range_is_summarized_instead_of_listing_every_day():
    from datetime import timedelta
    start = date(2023, 1, 12)
    days = [start + timedelta(days=i) for i in range(500)]
    window = TimeWindow(datetime(2023, 1, 12), datetime(2024, 5, 25))
    repo = LocatingRepo()
    result = common.missing_views_failure(repo, "M1", window, days)
    assert result.reason_code == "DAILY_VIEW_NOT_MATERIALISED"
    assert "2023-01-12" in result.message
    assert "(+495 more; 500 total)" in result.message
    assert len(result.message) < 300


# ---------------------------------------------------------------- real PostgreSQL ---------------------------------
psycopg2 = pytest.importorskip("psycopg2")
from factory_data.repository import PostgresRepository          # noqa: E402
from factory_data.settings import load_settings                  # noqa: E402
from tests.factory_data_p2 import pg_fixture as fx               # noqa: E402


@pytest.fixture()
def pg():
    try:
        conn = fx.connect()
    except Exception as exc:
        pytest.skip(f"NOT RUN: isolated PostgreSQL unavailable ({type(exc).__name__})")
    fx.load(conn)
    conn.autocommit = False
    cur = conn.cursor()
    cur.execute("DROP SCHEMA IF EXISTS mfgai_it_other CASCADE; CREATE SCHEMA mfgai_it_other")
    cur.execute("SET search_path TO mfgai_it"); conn.commit()
    repo = PostgresRepository(conn, load_settings(conn, stale_after_seconds=600))
    yield repo, conn
    conn.rollback()
    cur = conn.cursor(); cur.execute("DROP SCHEMA IF EXISTS mfgai_it_other CASCADE"); conn.commit()
    conn.close()


def _ddl(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
    conn.commit()


def test_pg_real_materialized_view_is_found_and_names_follow_factory_data_rule(pg):
    repo, conn = pg
    _ddl(conn, "CREATE MATERIALIZED VIEW mfgai_it.m_001_20261003 AS SELECT 1 AS startTime")
    assert view_name("M-001", date(2026, 10, 3)) == "m_001_20261003"
    assert repo.existing_views("M-001", [date(2026, 10, 1), date(2026, 10, 3), date(2026, 10, 4)]) == \
        [date(2026, 10, 1), date(2026, 10, 3)]


def test_pg_month_boundary_checks_every_calendar_day_in_one_call(pg):
    repo, conn = pg
    _ddl(conn, "CREATE TABLE mfgai_it.m_001_20261031 (a int); CREATE TABLE mfgai_it.m_001_20261101 (a int)")
    days = TimeWindow(datetime(2026, 10, 30, 20), datetime(2026, 11, 2, 4)).days()
    assert days == [date(2026, 10, 30), date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)]
    assert repo.existing_views("M-001", days) == [date(2026, 10, 31), date(2026, 11, 1)]
    assert repo.existing_views("M-001", []) == []


def test_pg_view_in_other_schema_is_located_but_never_read(pg):
    repo, conn = pg
    _ddl(conn, "ALTER TABLE mfgai_it.m_001_20261001 SET SCHEMA mfgai_it_other")
    assert repo.existing_views("M-001", [date(2026, 10, 1)]) == []
    assert repo.view_locations("M-001", [date(2026, 10, 1)]) == {date(2026, 10, 1): ["mfgai_it_other"]}
    r = production.get_production(repo, "M-001", W)
    # The unreachable view (27 parts) is not used. The raw history of this day has no counter readings, so
    # production stays unknown. With no raw-history path the reason is DAILY_VIEW_SCHEMA_MISMATCH (tested above).
    assert r.reason_code == "COUNTER_READINGS_MISSING" and r.data["part_count"] is None


def test_pg_view_absent_everywhere_falls_back_to_history(pg):
    repo, conn = pg
    _ddl(conn, "ALTER TABLE mfgai_it.m_001_20261001 RENAME TO m_001_20261001_x")
    assert repo.view_locations("M-001", [date(2026, 10, 1)]) == {}
    r = production.get_production(repo, "M-001", W)
    assert r.reason_code == "COUNTER_READINGS_MISSING" and r.data["part_count"] is None


def test_pg_repeated_checks_over_unchanged_data_are_consistent(pg):
    repo, _ = pg
    days = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 3, 4)).days()
    first = repo.existing_views("M-001", days)
    assert all(repo.existing_views("M-001", days) == first for _ in range(3))
    a = production.get_production(repo, "M-001", W)
    b = production.get_production(repo, "M-001", W)
    assert a.status == b.status == Status.SUCCESS and a.data["part_count"] == b.data["part_count"] == 27
