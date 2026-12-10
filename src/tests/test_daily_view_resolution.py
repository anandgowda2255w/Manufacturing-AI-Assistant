from datetime import date, datetime, timedelta
import threading
from unittest.mock import Mock

from factory_data import common, machine_status, oee, production
from factory_data.postgres_repository import PostgresRepository
from factory_data.results import Status
from factory_data.window import TimeWindow, view_name
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
DAY = date(2026, 10, 1)


class LocatingRepo(FakeRepo):
    def __init__(self, elsewhere=None):
        super().__init__()
        self.missing_view_days = set(W.days())
        self.elsewhere = elsewhere or {}

    def view_locations(self, machine_id, days):
        return {day: self.elsewhere[day] for day in days if day in self.elsewhere}


def test_history_with_view_in_another_schema_is_not_reported_as_unmaterialized():
    repo = LocatingRepo({DAY: ["plant_archive"]})
    result = production.get_production(repo, "M1", W)
    assert result.status == Status.UNAVAILABLE
    assert result.reason_code == "DAILY_VIEW_SCHEMA_MISMATCH"
    assert "plant_archive" in result.message and "2026-10-01" in result.message
    assert result.data is None


def test_history_without_view_anywhere_reports_unmaterialized():
    result = production.get_production(LocatingRepo(), "M1", W)
    assert result.status == Status.UNAVAILABLE
    assert result.reason_code == "DAILY_VIEW_NOT_MATERIALISED"
    assert "2026-10-01" in result.message
    assert "CalculateOee" in result.message
    assert "read-only" in result.message
    assert "No result" in result.message
    assert result.data is None


def test_no_history_is_no_data_even_if_a_catalogued_view_exists():
    repo = LocatingRepo({DAY: ["plant_archive"]})
    repo.history_exists = False
    assert production.get_production(repo, "M1", W).status == Status.NO_DATA


def test_failed_catalog_lookup_reports_unknown_location_not_unmaterialized():
    class Broken(LocatingRepo):
        def view_locations(self, *_args):
            raise RuntimeError("catalog permission denied")
    result = production.get_production(Broken(), "M1", W)
    assert result.status == Status.UNAVAILABLE
    assert result.reason_code == "DAILY_VIEW_LOCATION_UNAVAILABLE"
    assert "cannot be determined" in result.message
    assert result.data is None


def test_status_breakdown_uses_the_shared_schema_mismatch_diagnosis():
    repo = LocatingRepo({DAY: ["plant_archive"]})
    result = machine_status.get_status_breakdown(repo, "M1", W)
    assert result.status == Status.UNAVAILABLE
    assert result.reason_code == "DAILY_VIEW_SCHEMA_MISMATCH"
    assert "historical" in result.data_class.value


def test_some_missing_views_remain_a_partial_calculation():
    repo = FakeRepo()
    repo.missing_view_days = {date(2026, 10, 2)}
    window = TimeWindow(datetime(2026, 10, 1, 20), datetime(2026, 10, 2, 4))
    result = production.get_production(repo, "M1", window)
    assert result.status == Status.PARTIAL
    assert result.reason_code == "DAILY_VIEW_MISSING"
    assert not result.is_final
    assert any("2026-10-02" in warning for warning in result.warnings)


def test_inclusive_date_api_boundary_is_not_reported_as_an_extra_uncovered_day():
    window = TimeWindow(datetime(2026, 10, 1), datetime(2026, 10, 4))
    assert window.days() == [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3), date(2026, 10, 4)]
    assert window.coverage_days() == [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]


def test_non_midnight_end_date_remains_a_requested_coverage_day():
    window = TimeWindow(datetime(2026, 10, 1), datetime(2026, 10, 4, 0, 0, 1))
    assert window.coverage_days() == window.days()


def test_existing_views_batches_resolution_for_all_days():
    repo = PostgresRepository.__new__(PostgresRepository)
    query = Mock(return_value=[("m_001_20261001", True), ("m_001_20261002", False)])
    repo._q = query
    days = [date(2026, 10, 1), date(2026, 10, 2)]
    assert repo.existing_views("M-001", days) == [days[0]]
    query.assert_called_once()
    sql, params = query.call_args.args
    assert "unnest(%s::text[]) AS n" in sql
    assert "to_regclass(n)" in sql
    assert params == ([view_name("M-001", day) for day in days],)


def test_existing_views_empty_input_does_not_query():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo._q = Mock()
    assert repo.existing_views("M-001", []) == []
    repo._q.assert_not_called()


def test_view_locations_only_maps_catalogued_materialized_views():
    repo = PostgresRepository.__new__(PostgresRepository)
    days = [date(2026, 10, 1), date(2026, 10, 2)]
    query = Mock(return_value=[("m_001_20261002", "plant_archive")])
    repo._q = query
    assert repo.view_locations("M-001", days) == {days[1]: ["plant_archive"]}
    sql, params = query.call_args.args
    assert "FROM pg_class c JOIN pg_namespace n" in sql and "c.relname = ANY(%s)" in sql
    assert params == ([view_name("M-001", day) for day in days],)


def test_view_locations_empty_input_does_not_query():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo._q = Mock()
    assert repo.view_locations("M-001", []) == {}
    repo._q.assert_not_called()


def test_history_type_two_production_uses_raw_machine_data_query_without_daily_views():
    repo = PostgresRepository.__new__(PostgresRepository)
    query = Mock(return_value=[("M-002", 120, 90, 60, 5)])
    repo._q = query
    machine_config = machine("M-002", history_type=2)

    result = repo._time_and_part_count_raw(machine_config, W)

    assert result.machine_id == "M-002"
    assert result.tpt == 120 and result.tct == 90 and result.tot == 60 and result.tpct == 5
    sql, params = query.call_args.args
    assert "FROM machinerawdata" in sql
    assert "timestamp1 BETWEEN %s AND %s" in sql
    assert "daily view" not in str(sql).lower()
    assert params == ("M-002", W.start, W.end)


def test_missing_views_use_source_generated_read_only_daily_query():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo.history_rows_exist = Mock(return_value=True)
    rendered, params = repo._inline_daily_relation(W, "M-001")

    assert "generate_series(%s::date::timestamp, %s::date::timestamp, interval '1 day')" in rendered
    assert "CROSS JOIN LATERAL" in rendered
    assert "time_bucket('00:15:00'::interval" in rendered
    assert "FROM machinerealtimehistory" in rendered
    assert "day_ref.day_start::timestamp" in rendered
    assert "CREATE MATERIALIZED VIEW" not in rendered
    assert params == [W.start.date(), W.end.date(), "M-001"]


def test_inline_fallback_binds_each_requested_date_and_machine():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo.history_rows_exist = Mock(return_value=True)
    window = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 4, 14))
    relation, params = repo._inline_daily_relation(window, "M-VC9")
    assert "generate_series(%s::date::timestamp, %s::date::timestamp" in relation
    assert "machinerealtimehistory.machineid = %s::text" in relation
    assert params == [date(2026, 10, 1), date(2026, 10, 4), "M-VC9"]
    repo.history_rows_exist.assert_called_once_with("M-VC9", window)


def test_inline_fallback_refuses_to_coalesce_an_empty_source_to_zero():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo.history_rows_exist = Mock(return_value=False)
    try:
        repo._inline_daily_relation(W, "M-001")
    except LookupError as exc:
        assert "no historical source rows" in str(exc)
    else:
        raise AssertionError("empty historical source must not reach zero-valued SQL aggregates")


def test_may_2025_explicit_range_binds_dates_and_machine_without_interpolation():
    repo = PostgresRepository.__new__(PostgresRepository)
    repo.history_rows_exist = Mock(return_value=True)
    window = TimeWindow(datetime(2025, 5, 20), datetime(2025, 5, 27, 23, 59, 59))
    relation, params = repo._inline_daily_relation(window, "_FACTORY00001D01M01")
    assert "generate_series(%s::date::timestamp, %s::date::timestamp" in relation
    assert "machinerealtimehistory.machineid = %s::text" in relation
    assert params == [date(2025, 5, 20), date(2025, 5, 27), "_FACTORY00001D01M01"]


def test_history_coverage_uses_one_bounded_date_probe_query():
    repo = PostgresRepository.__new__(PostgresRepository)
    days = [date(2023, 1, 12), date(2025, 5, 20), date(2026, 6, 25)]
    repo._q = Mock(return_value=[(day,) for day in days])
    window = TimeWindow(datetime(2023, 1, 12), datetime(2026, 6, 25, 23, 59, 59))

    assert repo.history_days_with_rows("_FACTORY00001D01M01", window) == days
    repo._q.assert_called_once()
    query, params = repo._q.call_args.args
    assert "generate_series(%s::date::timestamp, %s::date::timestamp" in query
    assert "WHERE EXISTS (SELECT 1 FROM machinerealtimehistory AS h" in query
    assert "h.timestamp1 >= GREATEST(day_ref.day_start" in query
    assert "h.timestamp1 <= LEAST(day_ref.day_start + interval '1 day'" in query
    assert "timestamp1::date" not in query
    assert params == (date(2023, 1, 12), date(2026, 6, 25),
                      "_FACTORY00001D01M01", window.start, window.end)


def test_status_seconds_outer_status_parameter_precedes_fallback_dates(monkeypatch):
    import sys
    from types import SimpleNamespace
    from factory_data.machine_config import MachineConfig
    from factory_data.settings import FactorySettings

    # This tiny SQL fake preserves placeholder order while avoiding a DB driver
    # or connection. The production code still receives parameterized SQL.
    sql_stub = SimpleNamespace(SQL=lambda value: value, Identifier=lambda value: value)
    monkeypatch.setattr(sys.modules["psycopg2"], "sql", sql_stub, raising=False)
    monkeypatch.setitem(sys.modules, "psycopg2.sql", sql_stub)

    repo = PostgresRepository.__new__(PostgresRepository)
    repo._cached = FactorySettings(frequency_seconds=5, max_diff_part_count=1000)
    repo._tls = SimpleNamespace()
    repo.existing_views = Mock(return_value=[])
    repo.history_rows_exist = Mock(return_value=True)
    repo._q = Mock(return_value=[(0,)])
    machine_config = MachineConfig(
        "_FACTORY00001D01M01", "test", 1, 1, 1, 1, False, 100, 100, 100)
    window = TimeWindow(datetime(2025, 5, 20), datetime(2025, 5, 27, 23, 59, 59))

    assert repo.status_seconds(machine_config, window, "12") == 0

    query, params = repo._q.call_args.args
    assert query.startswith("SELECT coalesce(sum(cntstatus) FILTER (WHERE status=%s),0) FROM (")
    assert query.count("%s") == 7
    assert params == ["12", date(2025, 5, 20), date(2025, 5, 27),
                      machine_config.machine_id, machine_config.machine_id,
                      window.start, window.end]
    assert type(params[1]) is date and type(params[2]) is date
    assert params[3] == params[4] == machine_config.machine_id


def test_query_failure_logs_sqlstate_and_fingerprint_without_driver_message(caplog):
    from factory_data.errors import SourceQueryFailed

    class ProgrammingError(Exception):
        pgcode = "42883"
        pgerror = "ERROR: function time_bucket missing; password=do-not-log"
        diag = type("Diag", (), {"statement_position": "42"})()

    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def execute(self, *_args):
            raise ProgrammingError("password=do-not-log; function time_bucket missing")

    class Connection:
        closed = 0
        def cursor(self):
            return Cursor()
        def rollback(self):
            pass

    repo = PostgresRepository.__new__(PostgresRepository)
    repo._conn = Connection()
    repo._connect = None
    repo._query_lock = threading.RLock()
    with caplog.at_level("WARNING", logger="factory_data.postgres_repository"):
        try:
            repo._q("SELECT time_bucket(%s, timestamp1)", ("00:15:00",))
        except SourceQueryFailed as exc:
            assert exc.public_message == "A FactoryDB database query failed."
        else:
            raise AssertionError("query failure must remain a sanitized error")
    assert "sqlstate=42883" in caplog.text
    assert "query_id=" in caplog.text
    assert "position=42" in caplog.text
    assert "parameter_types=['str']" in caplog.text
    assert "function time_bucket missing" in caplog.text
    assert "operation=test_query_failure_logs_sqlstate_and_fingerprint_without_driver_message" in caplog.text
    assert "password=do-not-log" not in caplog.text
    assert "SELECT time_bucket" in caplog.text


def test_postgres_repository_composes_inline_fallback_when_driver_is_installed():
    import pytest
    psql = pytest.importorskip("psycopg2.sql")
    repo = PostgresRepository.__new__(PostgresRepository)
    repo.existing_views = Mock(return_value=[])
    repo.history_rows_exist = Mock(return_value=True)
    query, params = repo._union_days("M-001", W, "machineid, starttime, tpct")
    rendered = query.as_string(None)
    assert "CROSS JOIN LATERAL" in rendered
    assert "time_bucket('00:15:00'::interval" in rendered
    assert "WHERE machineid = %s AND starttime BETWEEN %s AND %s" in rendered
    assert params == [W.start.date(), W.end.date(), "M-001", "M-001", W.start, W.end]


def test_production_screen_repository_query_uses_shift_rows_and_five_day_counter_lookback():
    import pytest
    pytest.importorskip("psycopg2.sql")
    from factory_data.settings import FactorySettings

    repo = PostgresRepository.__new__(PostgresRepository)
    from types import SimpleNamespace
    repo._cached = FactorySettings(frequency_seconds=5, max_diff_part_count=1000,
                                   oee_perf_calc=0, default_msg_seconds=60,
                                   frequency_seconds_raw=1)
    repo._tls = SimpleNamespace()
    repo._q = Mock(return_value=[])
    window = TimeWindow(datetime(2025, 5, 20, 6), datetime(2025, 5, 20, 14))
    repo.production_screen_shift_rows(
        machine("M-001"), window, window.end, known_views=[],
        counter_lookback_start=datetime(2025, 5, 15, 6))
    query, params = repo._q.call_args.args
    rendered = query.as_string(None)
    assert "source_view_date" in rendered
    assert "next_partcount::numeric AS tpct" in rendered
    assert "lead(starttime) OVER (ORDER BY starttime)" in rendered
    assert "s.status='11'" in rendered and "s.status!='11'" in rendered
    # 25 Nov 2026: like FactoryDB's main query, only the shift window is read - the 5-day look-back days are not
    # (reading them merged a counter run crossing the shift start into the run before it: NOVA-02 20 Nov 2026,
    # shift A 220 instead of FactoryDB's 221). The look-back replaces the first row afterwards, in production_screen.
    assert "current_first" not in rendered and "previous AS" not in rendered
    assert datetime(2025, 5, 15, 6) not in params
    assert params[-1] == datetime(2025, 5, 20, 14)


def test_factory_db_source_query_has_only_bound_machine_value_after_day_binding():
    from factory_data.postgres_repository import _INLINE_DAILY_VIEW_SQL

    assert "day_ref.day_start::timestamp" in _INLINE_DAILY_VIEW_SQL
    assert "day_ref.day_start::timestamp + interval '1 day'" in _INLINE_DAILY_VIEW_SQL
    assert _INLINE_DAILY_VIEW_SQL.count("%s") == 1
    assert "machinerealtimehistory.machineid = %s::text" in _INLINE_DAILY_VIEW_SQL


def test_inline_daily_query_has_one_valid_history_range_predicate():
    from factory_data.postgres_repository import _INLINE_DAILY_VIEW_SQL

    assert _INLINE_DAILY_VIEW_SQL.count("WHERE machinerealtimehistory.timestamp1 >=") == 1
    assert "timestamp1 >=  \n WHERE" not in _INLINE_DAILY_VIEW_SQL
    assert "machinerealtimehistory.timestamp1 <=   (day_ref.day_start::timestamp + interval '1 day')" in _INLINE_DAILY_VIEW_SQL


def test_inline_query_projects_fields_consumed_by_daily_analytics():
    from factory_data.postgres_repository import _INLINE_DAILY_VIEW_SQL

    for expression in (
        "min(a.timestamp1) AS starttime", "max(a.timestamp1) AS endtime",
        "a.machineid", "count(a.status) AS cntstatus", "AS tpct", "AS calctpt",
        "AS calctot", "AS calctct", "a.mainprogramname", "a.productid",
        "a.workorderid", "a.stdcycletime", "a.yieldcoefficient", "a.commondowntime",
    ):
        assert expression.lower() in _INLINE_DAILY_VIEW_SQL.lower()


def test_missing_views_with_raw_history_proceed_using_fallback_capability():
    class SourceFallbackRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo()
    result = production.get_production(repo, "M1", W)
    assert result.status == Status.SUCCESS
    assert result.data["part_count"] == 100
    assert any("CreateMachineView SELECT read-only" in warning for warning in result.warnings)


def test_missing_views_without_raw_history_remain_no_data():
    class SourceFallbackRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo()
    repo.history_exists = False
    result = production.get_production(repo, "M1", W)
    assert result.status == Status.NO_DATA
    assert result.data is None


def test_missing_views_do_not_block_historical_oee_inputs():
    class SourceFallbackRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo()
    result = oee.get_oee(repo, "M1", W, now=lambda: datetime(2026, 10, 2))
    assert result.status == Status.SUCCESS
    assert result.data["oee_pct"] is not None
    assert any("CreateMachineView SELECT read-only" in warning for warning in result.warnings)


def test_complete_dataset_oee_path_uses_fallback_and_returns_historical_result():
    class SourceFallbackRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo()
    window = TimeWindow(datetime(2023, 1, 12), datetime(2026, 6, 25, 23, 59, 59))
    repo.missing_view_days = set(window.days())
    result = oee.get_oee(repo, "M1", window, now=lambda: datetime(2026, 7, 1))
    assert result.status == Status.SUCCESS
    assert result.data["oee_pct"] is not None
    assert any("CreateMachineView SELECT read-only" in warning for warning in result.warnings)


def test_explicit_may_2025_oee_range_uses_historical_fallback_path():
    class SourceFallbackRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

    repo = SourceFallbackRepo()
    window = TimeWindow(datetime(2025, 5, 20), datetime(2025, 5, 27, 23, 59, 59))
    repo.missing_view_days = set(window.days())
    result = oee.get_oee(repo, "M1", window, now=lambda: datetime(2025, 6, 1))
    assert result.status == Status.SUCCESS
    assert result.data["oee_pct"] is not None
    assert any("CreateMachineView SELECT read-only" in warning for warning in result.warnings)


def test_coverage_query_failure_is_error_not_no_data_or_zero():
    from factory_data.errors import SourceTimeout

    class CoverageFailureRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

        def history_days_with_rows(self, _machine_id, _window):
            raise SourceTimeout()

    result = production.get_production(CoverageFailureRepo(), "M1", W)
    assert result.status == Status.ERROR
    assert result.reason_code == "TIMEOUT"
    assert result.data is None


def test_dates_without_raw_records_are_partial_not_zero():
    class CoverageRepo(LocatingRepo):
        supports_source_daily_view_fallback = True

        def history_days_with_rows(self, _machine_id, _window):
            return [DAY]

    window = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 2, 14))
    result = production.get_production(CoverageRepo(), "M1", window)
    assert result.status == Status.PARTIAL
    assert result.reason_code == "HISTORICAL_DATES_WITHOUT_RECORDS"
    assert result.data["part_count"] == 100
    assert any("2026-10-02" in warning and "not zero production" in warning
               for warning in result.warnings)


def test_empty_materialized_view_with_raw_history_is_treated_as_missing():
    # A daily view created before its history was inserted is an empty snapshot; it must not hide the data.
    repo = PostgresRepository.__new__(PostgresRepository)
    days = [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]
    names = [view_name("M-001", d) for d in days]
    repo._q = Mock(return_value=[(names[0], True, False), (names[1], True, True), (names[2], True, True)])
    repo.history_rows_exist_many = Mock(return_value=[True, False])     # day 2 has history, day 3 none
    assert repo.existing_views("M-001", days) == [days[0], days[2]]
    windows = repo.history_rows_exist_many.call_args.args[1]
    assert [w.start.date() for w in windows] == [days[1], days[2]]
    assert all(w.end - w.start == timedelta(days=1) for w in windows)
    assert "pg_relation_size" in repo._q.call_args.args[0] and "relkind = 'm'" in repo._q.call_args.args[0]


def test_non_empty_views_do_not_probe_history():
    repo = PostgresRepository.__new__(PostgresRepository)
    days = [date(2026, 10, 1)]
    repo._q = Mock(return_value=[(view_name("M-001", days[0]), True, False)])
    repo.history_rows_exist_many = Mock()
    assert repo.existing_views("M-001", days) == days
    repo.history_rows_exist_many.assert_not_called()
