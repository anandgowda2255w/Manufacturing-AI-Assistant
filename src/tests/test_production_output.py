from datetime import datetime
from unittest.mock import patch

import pytest

from backend import function_registry
from factory_data import orders
from factory_data.errors import SourceSchemaMismatch
from factory_data.postgres_repository import PostgresRepository
from factory_data.results import Result, Status
from llm import assistant, function_selector
from llm.function_schemas import FUNCTION_SCHEMAS


OUTPUT_COLS = {"pocode", "picode", "sctplandate", "sctworkcentercode", "sctstartexecution",
               "sctfinishexecution", "sctpartoutputproductionqty", "sctrejectionqty", "sctstatus"}
WORKCENTRE_COLS = {"code", "machinename", "description", "type1", "machineid"}


def _output_row(pocode, machine="_FACTORY00001D01M10", output=0, rejected=0, status=2):
    return {
        "pocode": pocode, "picode": pocode + 1000,
        "sctplandate": datetime(2025, 5, 20), "sctworkcentercode": "WC-" + str(pocode),
        "sctstartexecution": datetime(2025, 5, 20, 8), "sctfinishexecution": datetime(2025, 5, 20, 9),
        "sctpartoutputproductionqty": output, "sctrejectionqty": rejected, "sctstatus": status,
        "machine_id": machine, "machine_name": "VC-38", "workcentre_code": "WC-" + str(pocode),
        "workcentre_name": "VC-38", "workcentre_description": "Verified work centre",
        "workcentre_type": 1,
    }


def test_repository_uses_machine_join_and_each_explicit_date_axis():
    repo = PostgresRepository.__new__(PostgresRepository)
    statements = []

    def fake_q(sql, params=()):
        statements.append((str(sql), params))
        return []

    repo._q = fake_q
    with patch.object(repo, "_public_relation_exists", return_value=True), \
         patch.object(repo, "_public_columns", side_effect=lambda table: OUTPUT_COLS if table == "productionoutfile" else WORKCENTRE_COLS):
        for basis, column in (("planned_date", "sctplandate"),
                              ("execution_start", "sctstartexecution"),
                              ("execution_finish", "sctfinishexecution")):
            repo.production_output_rows({"machine_ids": ["M01"], "start_date": "2025-05-01",
                                         "end_date": "2025-05-31", "date_basis": basis, "limit": 25})
            sql, params = statements[-1]
            assert "FROM public.productionoutfile op JOIN public.workcentre wc ON op.sctworkcentercode = wc.code" in sql
            assert f"op.{column} >= %s::date AND op.{column} < (%s::date + interval '1 day')" in sql
            assert "productioninfile" not in sql and "erpinputfiledetails" not in sql
            assert params == [["M01"], "2025-05-01", "2025-05-31", 25]


def test_repository_missing_output_relation_fails_before_select():
    repo = PostgresRepository.__new__(PostgresRepository)
    statements = []
    repo._q = lambda sql, params=(): statements.append((sql, params)) or []
    with patch.object(repo, "_public_relation_exists", side_effect=lambda name: name == "workcentre"):
        with pytest.raises(SourceSchemaMismatch, match="productionoutfile"):
            repo.production_output_rows({"machine_ids": ["M01"]})
    assert not any("FROM public.productionoutfile op JOIN public.workcentre" in str(sql) for sql, _ in statements)


def test_production_output_aggregates_source_rows_and_keeps_zero_records():
    rows = [_output_row(i, output=qty, rejected=rej)
            for i, qty, rej in [(1, 10, 1), (2, 7, 0), (3, 5, 1), (4, 3, 1), (5, 2, 0)]]
    rows.extend(_output_row(i, output=0, rejected=0) for i in range(6, 40))
    result = orders.get_production_output(
        type("Repo", (), {"production_output_rows": lambda self, filters: rows})(),
        machine_ids=["_FACTORY00001D01M10"])

    assert result.status == Status.SUCCESS
    assert result.data["record_count"] == 39
    assert result.data["total_recorded_output"] == 27
    assert result.data["total_recorded_rejections"] == 3
    assert sum(record["output_quantity"] > 0 for record in result.data["records"]) == 5
    assert result.data["records"][-1]["output_quantity"] == 0
    assert result.data["records"][0]["status"] == "Completed"


def test_production_output_empty_is_no_data_not_zero_result():
    result = orders.get_production_output(
        type("Repo", (), {"production_output_rows": lambda self, filters: []})(),
        machine_ids=["M01"])
    assert result.status == Status.NO_DATA
    assert result.data is None


def test_production_output_limit_uses_lookahead_and_discloses_displayed_record_scope():
    rows = [_output_row(i, output=2) for i in (1, 2, 3)]
    captured = {}
    class Repo:
        def production_output_rows(self, filters):
            captured.update(filters)
            return rows
    result = orders.get_production_output(Repo(), machine_ids=["_FACTORY00001D01M10"], limit=2)
    assert captured["limit"] == 3
    assert result.data["record_count"] == 2
    assert result.data["retrieved_record_count"] == 3
    assert result.data["displayed_record_count"] == 2
    assert result.data["matching_record_count_lower_bound"] == 3
    assert result.data["total_matching_record_count"] is None
    assert result.data["total_recorded_output"] == 4
    assert result.data["truncated"] is True
    assert result.data["totals_scope"] == "displayed_records"


def test_production_output_detail_table_shows_records_without_a_chart():
    from dashboard.charts import build_detail_table

    table = build_detail_table("get_production_output", {"data": {"records": [{
        "output_record_id": 9, "machine_id": "M01", "output_quantity": 2,
        "rejection_quantity": 1, "planned_date": "2025-05-20", "status": "Completed",
    }]}})
    assert table.loc[0, "Output Record ID"] == 9
    assert table.loc[0, "Recorded Output"] == 2
    assert table.loc[0, "Recorded Rejections"] == 1


@pytest.mark.parametrize("kwargs,code", [
    ({"start_date": "2025-05-01"}, "INVALID_PERIOD"),
    ({"start_date": "2025-05-02", "end_date": "2025-05-01", "date_basis": "planned_date"}, "INVALID_PERIOD"),
    ({"start_date": "2025-05-01", "end_date": "2025-05-31"}, "OUTPUT_DATE_BASIS_REQUIRED"),
])
def test_production_output_invalid_date_filters_fail_before_repository(kwargs, code):
    repo = type("Repo", (), {"production_output_rows": lambda self, filters: pytest.fail("query must not run")})()
    result = orders.get_production_output(repo, machine_ids=["M01"], **kwargs)
    assert result.status == Status.INVALID_INPUT
    assert result.reason_code == code


def test_function_registry_uses_authorized_scope_and_denies_requested_machine():
    service = type("Service", (), {})()
    captured = {}
    service.production_output = lambda **kwargs: (captured.update(kwargs) or
        Result.success({"record_count": 0}))
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"M01", "M02"}), \
         patch.object(function_registry, "get_service", return_value=service):
        ok = function_registry.get_production_output(user_id="user")
        denied = function_registry.get_production_output(machine_ids=["M03"], user_id="user")
    assert ok["status"] == "success"
    assert captured["machine_ids"] == ["M01", "M02"]
    assert denied["state"] == "UNAUTHORIZED"


def test_chatbot_routes_output_queries_separately_from_imported_orders():
    with patch.object(function_selector, "extract_machine_mentions", return_value=["M01"]):
        output = function_selector.select_function("Show production output records for M01 from May 1 to May 31 2025")
        planned = function_selector.select_function("Show output records for M01 by planned date from May 1 to May 31 2025")
        orders_selection = function_selector.select_function("Show production orders for M01")
    assert output["function"] == "get_production_output"
    assert output["arguments"]["machine_ids"] == ["M01"]
    assert planned["arguments"]["date_basis"] == "planned_date"
    assert orders_selection["function"] == "get_production_order_progress"
    assert orders_selection["arguments"].get("tasks_only") is not True


def test_chatbot_never_asks_date_axis_and_defaults_to_record_period():
    from factory_data.orders import DEFAULT_OUTPUT_DATE_BASIS
    assert assistant._production_output_date_basis_prompt("get_production_output", {
        "start_date": "2025-05-01", "end_date": "2025-05-31", "date_basis": None}) is None
    out = assistant._default_production_method("get_production_output", {"date_basis": None})
    assert out["date_basis"] == DEFAULT_OUTPUT_DATE_BASIS == "record_period"
    # an explicitly named axis is never overridden
    assert assistant._default_production_method("get_production_output", {"date_basis": "planned_date"})["date_basis"] == "planned_date"
    assert "date_basis" in next(s for s in FUNCTION_SCHEMAS if s["name"] == "get_production_output")["parameters"]["properties"]


def test_chatbot_executes_output_request_without_date_axis_clarification():
    selection = {"intent": "manufacturing", "function": "get_production_output", "arguments": {
        "machine_ids": ["M01"], "start_date": None, "end_date": None, "date_basis": None}}
    captured = {}

    def execute(name, args, *a, **k):
        captured.update(args)
        return {"intent": "manufacturing", "needs_params": False, "reply": "ok", "error": False}
    with patch.object(assistant, "_unauthenticated_pipeline_allowed", return_value=True), \
         patch.object(assistant, "_early_authorization_check", return_value=None), \
         patch.object(assistant, "_current_state_selection", return_value=None), \
         patch.object(assistant, "_specialized_tool_selection", return_value=selection), \
         patch.object(assistant, "get_db_date_range", return_value={"min_date": "2025-01-01", "max_date": "2025-12-31"}), \
         patch.object(assistant, "_application_reference_date", return_value="2025-12-31"), \
         patch.object(assistant, "_validate_machine_authorization", return_value=None), \
         patch.object(assistant, "_validate_machine_existence", return_value=None), \
         patch.object(assistant, "_resolve_machine_params", side_effect=lambda fn, args, query, user_id=None: (dict(args), None)), \
         patch.object(assistant, "_apply_ranking_authorization_scope", side_effect=lambda fn, args, user: args), \
         patch.object(assistant, "_execute_and_respond", side_effect=execute):
        response = assistant._process_query_impl(
            "Show production output for M01 from May 1 to May 31 2025", [], None, user_id="operator")
    assert response["needs_params"] is False
    assert captured["date_basis"] == "record_period"
    assert (captured["start_date"], captured["end_date"]) == ("2025-05-01", "2025-05-31")


def test_output_response_reports_exact_recorded_totals_without_llm_reinterpretation():
    from llm.assistant import generate_response

    text, recommendations = generate_response("get_production_output", {}, {"status": "success", "state": "SUCCESS",
        "data": {"record_count": 39, "total_recorded_output": 27, "total_recorded_rejections": 3,
                 "filters": {"machine_ids": ["M01"], "start_date": None, "end_date": None},
                 "records": [], "truncated": False}})
    assert recommendations == []
    assert "39" in text and "27 parts of output" in text and "3 rejected parts" in text
    assert "order-creation dates are not available" in text
