from unittest.mock import patch

from backend import function_registry
from llm import assistant, function_selector
from factory_data.results import Result
from factory_data.postgres_repository import PostgresRepository
from llm.function_schemas import FUNCTION_SCHEMAS


def test_clear_setup_and_erp_requests_do_not_depend_on_router_classification():
    with patch.object(function_selector, "extract_machine_mentions", return_value=["_FACTORY00001D01M13"]), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("deterministic supported route expected")):
        setup = function_selector.select_function("Show setup time for _FACTORY00001D01M13 during April 2026")
        orders = function_selector.select_function("Show production orders for _FACTORY00001D01M13")
    assert setup["function"] == "get_machine_setup_time"
    assert setup["arguments"]["machine_id"] == "_FACTORY00001D01M13"
    assert orders["function"] == "get_production_order_progress"
    assert orders["arguments"]["machine_ids"] == ["_FACTORY00001D01M13"]
    with patch.object(function_selector, "extract_machine_mentions", return_value=[]), \
         patch.object(function_selector, "route_query", side_effect=AssertionError("deterministic supported route expected")):
        latest = function_selector.select_function("Show the latest production orders available to me")
    assert latest["function"] == "get_production_order_progress"
    assert latest["arguments"]["latest"] is True


def test_supported_erp_request_bypasses_classifier_and_does_not_need_history_bounds():
    selection = {"intent": "manufacturing", "function": "get_production_order_progress",
                 "arguments": {"machine_ids": None}}
    captured = {}
    with patch.object(assistant, "_early_authorization_check", return_value=None), \
         patch.object(assistant, "_current_state_selection", return_value=None), \
         patch.object(assistant, "_specialized_tool_selection", return_value=selection), \
         patch.object(assistant, "classify_query", side_effect=AssertionError("classifier must not reject verified ERP tool")), \
         patch.object(assistant, "get_db_date_range", return_value={"min_date": None, "max_date": None}), \
         patch.object(assistant, "_application_reference_date", return_value=None), \
         patch.object(assistant, "_handle_fresh_query", side_effect=lambda *a, **kw: captured.update(kw) or {"ok": True}):
        response = assistant._process_query_impl("Show production orders available to me", [], None, user_id="operator")
    assert response == {"ok": True}
    assert captured["selection_override"] is selection


def test_latest_order_query_uses_the_verified_execution_start_order():
    service = type("Service", (), {})()
    captured = {}
    service.production_orders = lambda **kwargs: (captured.update(kwargs) or Result.success({"tasks": []}))
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}), \
         patch.object(function_registry, "get_service", return_value=service):
        result = function_registry.get_production_order_progress(
            machine_ids=["_FACTORY00001D01M13"], latest=True, user_id="operator")
    assert result["status"] == "success"
    assert captured["order_by"] == "execution_start"


def test_order_lookup_denies_unauthorized_machine_before_service_call():
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13"}), \
         patch.object(function_registry, "get_service", side_effect=AssertionError("must not query")):
        result = function_registry.get_production_order_progress(
            machine_ids=["_FACTORY00001D01M16"], user_id="operator")
    assert result["state"] == "UNAUTHORIZED"


def test_order_lookup_uses_only_authorized_scope():
    service = type("Service", (), {})()
    captured = {}
    service.production_orders = lambda **kwargs: (captured.update(kwargs) or Result.success({"tasks": []}))
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"_FACTORY00001D01M13", "_FACTORY00001D01M18"}), \
         patch.object(function_registry, "get_service", return_value=service):
        result = function_registry.get_production_order_progress(user_id="operator")
    assert result["status"] == "success"
    assert result["data"] == {"tasks": []}
    assert captured["machine_ids"] == ["_FACTORY00001D01M13", "_FACTORY00001D01M18"]


def test_erp_question_routes_date_dimension_without_treating_import_time_as_creation():
    planned = function_selector.select_function(
        "Show production tasks scheduled between 20-05-2025 and 27-05-2025")
    completed = function_selector.select_function(
        "Show completed production orders between 20-05-2025 and 27-05-2025")
    created = function_selector.select_function(
        "Show production orders created between 20-05-2025 and 27-05-2025")
    assert planned["function"] == "get_production_order_progress"
    assert planned["arguments"]["date_basis"] == "planned_date"
    assert completed["arguments"]["date_basis"] == "execution_finish"
    assert completed["arguments"]["status"] == 2
    assert created["arguments"]["date_basis"] == "order_created"


def test_postgres_order_machine_scope_is_parameterized_and_tool_schema_is_registered():
    repo = PostgresRepository.__new__(PostgresRepository)
    with patch.object(repo, "_public_relation_exists", return_value=True), \
         patch.object(repo, "_public_columns", return_value=set()), \
         patch.object(repo, "_q", return_value=[]) as query:
        repo.order_rows({"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"], "limit": 9})
    sql, params = query.call_args.args
    assert "FROM public.productionoutfile op" in sql and "public.workcentre wc" in sql
    assert "wc.machineid = ANY(%s)" in sql
    assert ["_FACTORY00001D01M13", "_FACTORY00001D01M16"] in params
    registry_names = set(function_registry.FUNCTION_REGISTRY)
    assert {schema["name"] for schema in FUNCTION_SCHEMAS} <= registry_names

