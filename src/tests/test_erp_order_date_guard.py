from unittest.mock import patch

from backend import function_registry
from factory_data.results import Result
from factory_data.postgres_repository import PostgresRepository


def test_order_creation_date_filter_fails_closed_without_repository_call():
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", side_effect=AssertionError("must not run an unverified date query")):
        result = function_registry.get_production_order_progress(
            machine_ids=None, start_date="2025-05-20", end_date="2025-05-27",
            date_basis="order_created", user_id="operator")

    assert result["status"] == "error"
    assert result["reason_code"] == "ORDER_CREATION_DATE_UNVERIFIED"


def test_verified_planned_task_date_is_forwarded_to_service():
    captured = {}
    service = type("Service", (), {"production_orders": lambda self, **kwargs:
        (captured.update(kwargs) or Result.success({"tasks": []}))})()
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", return_value=service):
        result = function_registry.get_production_order_progress(
            machine_ids=None, start_date="2025-05-20", end_date="2025-05-27",
            date_basis="planned_date", user_id="operator")
    assert result["status"] == "success"
    assert captured["date_basis"] == "planned_date"
    assert captured["start_date"] == "2025-05-20" and captured["end_date"] == "2025-05-27"


def test_missing_task_date_axis_is_rejected_before_repository_call():
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", side_effect=AssertionError("must ask for axis")):
        result = function_registry.get_production_order_progress(
            machine_ids=None, start_date="2025-05-20", end_date="2025-05-27", user_id="operator")
    assert result["state"] == "INVALID_INPUT"
    assert result["reason_code"] == "ORDER_DATE_BASIS_REQUIRED"


def test_creation_date_axis_is_never_substituted_with_import_or_closure_time():
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", side_effect=AssertionError("must fail closed")):
        result = function_registry.get_production_order_progress(
            machine_ids=None, start_date="2025-05-20", end_date="2025-05-27",
            date_basis="order_created", user_id="operator")
    assert result["reason_code"] == "ORDER_CREATION_DATE_UNVERIFIED"
    assert "readtimesatmp" in result["message"] and "closedtimestamp" in result["message"]


def test_order_task_sql_uses_allowlisted_date_column_and_parameter_order():
    repo = PostgresRepository.__new__(PostgresRepository)
    captured = []
    repo._q = lambda sql, params=(): (captured.append((str(sql), params)) or [])
    input_cols = set(repo.ORDER_INPUT_COLS)
    output_cols = set(repo.ORDER_OUTPUT_COLS) | {"sctplandate"}
    with patch.object(repo, "_public_relation_exists", return_value=True), \
         patch.object(repo, "_public_columns", side_effect=lambda table: input_cols if table == "productioninfile"
                     else output_cols | {"sctstartexecution", "sctfinishexecution"}
                     if table == "productionoutfile" else {"code", "machineid", "machinename"}):
        for basis, column in (("planned_date", "sctplandate"),
                              ("execution_start", "sctstartexecution"),
                              ("execution_finish", "sctfinishexecution")):
            repo.order_rows({"machine_ids": ["M-01"], "date_basis": basis,
                             "start_date": "2025-05-20", "end_date": "2025-05-27", "limit": 12})
            sql, params = captured[-1]
            assert "FROM public.productionoutfile op JOIN public.productioninfile ip ON op.picode = ip.picode" in sql
            assert "LEFT JOIN public.workcentre wc ON op.sctworkcentercode = wc.code" in sql
            assert f"op.{column} >= %s::date AND op.{column} < (%s::date + interval '1 day')" in sql
            assert params == [["M-01"], "2025-05-20", "2025-05-27", 12]
    assert "ip.sapfinishmaterialdescription" in sql
    assert "ip.sapoperationsequenceno" in sql and "ip.sapoperataiontext" in sql


def test_task_only_finish_date_filter_needs_no_imported_order_relation():
    repo = PostgresRepository.__new__(PostgresRepository)
    captured = []
    repo._q = lambda sql, params=(): (captured.append((str(sql), params)) or [])
    output_cols = set(repo.ORDER_OUTPUT_COLS) | {"sctfinishexecution"}
    with patch.object(repo, "_public_relation_exists", return_value=True), \
         patch.object(repo, "_public_columns", side_effect=lambda table: output_cols
                     if table == "productionoutfile" else {"code", "machineid", "machinename"}):
        repo.order_rows({"tasks_only": True, "machine_ids": ["M-01"], "date_basis": "execution_finish",
                         "start_date": "2025-05-20", "end_date": "2025-05-27", "status": 2, "limit": 8})
    sql, params = captured[0]
    # When the ERP input table exists the task keeps its order fields (LEFT JOIN: tasks without an
    # input row are still listed); the task listing never requires it.
    assert "LEFT JOIN public.productioninfile ip ON op.picode = ip.picode" in sql
    assert "op.sctfinishexecution >= %s::date" in sql
    assert "op.sctstatus = %s" in sql
    assert params == [["M-01"], "2025-05-20", "2025-05-27", 2, 8]


def test_dmy_order_date_range_is_normalized_as_day_month_year():
    from llm.assistant import _resolve_dates_from_query
    result = _resolve_dates_from_query(
        "Show production orders created between 20-05-2025 and 27-05-2025",
        {"date_basis": "order_created"},
        {"min_date": "2020-01-01", "max_date": "2026-12-31", "reference_date": "2026-10-30"},
    )
    assert result["start_date"] == "2025-05-20"
    assert result["end_date"] == "2025-05-27"


def test_latest_task_request_is_allowed_to_use_verified_execution_timestamp():
    service_result = Result.success({"tasks": []})
    captured = {}
    service = type("Service", (), {
        "production_orders": lambda self, **kwargs: (captured.update(kwargs) or service_result)
    })()
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", return_value=service):
        result = function_registry.get_production_order_progress(
            machine_ids=None, latest=True, tasks_only=True, user_id="operator")

    assert result["status"] == "success"
    assert captured == {"order": None, "machine_ids": ["M-01"], "status": None,
                        "limit": 50, "tasks_only": True, "order_by": "execution_start"}


def test_latest_order_request_orders_by_verified_execution_start():
    # FactoryDB has no order-creation date, but each task's execution start is verified; "latest" orders
    # by it (and the answer says so) instead of refusing.
    captured = {}
    service = type("Service", (), {
        "production_orders": lambda self, **kwargs: (captured.update(kwargs) or Result.success({"tasks": []}))
    })()
    with patch.object(function_registry, "_authorized_ids", return_value=["M-01"]), \
         patch.object(function_registry, "get_service", return_value=service):
        result = function_registry.get_production_order_progress(
            machine_ids=None, latest=True, tasks_only=False, user_id="operator")
    assert result["status"] == "success"
    assert captured["order_by"] == "execution_start"


def test_task_listing_without_input_table_does_not_join_it():
    repo = PostgresRepository.__new__(PostgresRepository)
    captured = []
    repo._q = lambda sql, params=(): (captured.append((str(sql), params)) or [])
    output_cols = set(repo.ORDER_OUTPUT_COLS)
    with patch.object(repo, "_public_relation_exists", side_effect=lambda t: t != "productioninfile"), \
         patch.object(repo, "_public_columns", side_effect=lambda table: output_cols
                     if table == "productionoutfile" else {"code", "machineid", "machinename"}):
        repo.order_rows({"tasks_only": True, "machine_ids": ["M-01"], "limit": 8})
    assert "productioninfile" not in captured[0][0]
