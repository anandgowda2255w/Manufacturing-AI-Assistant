import pytest

from factory_data.errors import SourceSchemaMismatch
from factory_data.postgres_repository import PostgresRepository


def _repo_with_tables(existing):
    repo = object.__new__(PostgresRepository)
    statements = []

    def fake_q(statement, params=()):
        statements.append((statement, params))
        if "pg_catalog.pg_class" in statement:
            return [("public", params[0], "r", True)] if params[0] in existing else []
        raise AssertionError("Manufacturing query must not run after a missing-table check")

    repo._q = fake_q
    return repo, statements


def test_order_source_missing_table_fails_closed_before_manufacturing_query():
    repo, statements = _repo_with_tables({"productionoutfile", "workcentre"})

    with pytest.raises(SourceSchemaMismatch, match="productioninfile"):
        repo.order_rows({"order": "PO-1"})

    lookups = [(sql, params) for sql, params in statements if "pg_catalog.pg_class" in sql]
    assert [params[0] for _sql, params in lookups] == ["productioninfile", "productionoutfile", "workcentre"]
    assert all("n.nspname='public'" in sql for sql, _params in lookups)


def test_order_source_inventory_reports_missing_table_distinctly():
    repo, _ = _repo_with_tables({"productionoutfile", "workcentre"})

    assert repo.order_missing_columns() == ["productioninfile (not present in public schema) (table missing)"]


def test_input_only_orders_also_fail_closed_when_input_table_is_absent():
    repo, statements = _repo_with_tables({"productionoutfile", "workcentre"})

    with pytest.raises(SourceSchemaMismatch):
        repo.order_rows({"input_only": True, "order": "PO-1"})

    assert len(statements) == 1  # public-schema existence check only
    assert all(params == ("productioninfile",) for _sql, params in statements)


def test_search_path_visible_relation_in_non_current_schema_is_accepted():
    repo = object.__new__(PostgresRepository)
    def fake_q(sql, params=()):
        if "pg_catalog.pg_class" in sql:
            return [("factory", params[0], "v", True)]
        return [("machineid",)]
    repo._q = fake_q

    assert repo._table_exists("dailyview") is True
    assert repo._columns("dailyview") == {"machineid"}


def test_relation_inventory_reports_relation_outside_search_path():
    repo = object.__new__(PostgresRepository)
    repo._q = lambda sql, params=(): [("archive", params[0], "m", False)]

    assert repo._table_exists("productioninfile") is False
    assert "exists in schema archive but is not visible" in repo._relation_diagnostic("productioninfile")


def test_execution_task_listing_uses_verified_output_and_workcentre_without_order_input():
    repo = object.__new__(PostgresRepository)
    statements = []
    present = {"productionoutfile", "workcentre"}  # productioninfile is absent, as in backup evidence
    columns = {
        "productionoutfile": set(PostgresRepository.ORDER_OUTPUT_COLS),
        "workcentre": {"code", "machineid", "machinename"},
    }

    def fake_q(sql, params=()):
        statements.append((sql, params))
        if "pg_catalog.pg_class" in sql:
            return [("public", params[0], "r", True)] if params[0] in present else []
        if "information_schema.columns" in sql:
            return [(column,) for column in columns.get(params[0], set())]
        if "FROM public.productionoutfile op JOIN public.workcentre wc" in sql:
                output = {"pocode": 42, "sctworkcentercode": "WC-1", "sctstatus": 1,
                          "sctpartoutputproductionqty": 17, "sctrejectionqty": 0}
                return [(None,) * len(PostgresRepository.ORDER_INPUT_COLS) +
                        tuple(output.get(column) for column in PostgresRepository.ORDER_OUTPUT_COLS) +
                        ("M-01", "TC-8")]
        raise AssertionError(f"Unexpected query: {sql}")

    repo._q = fake_q
    rows = repo.order_rows({"tasks_only": True, "machine_ids": ["M-01"], "status": 1, "limit": 7})

    assert len(rows) == 1
    assert rows[0]["pocode"] == 42 and rows[0]["sctstatus"] == 1 and rows[0]["machine_id"] == "M-01"
    assert rows[0]["workcentre_name"] == "TC-8"
    sql, params = statements[-1]
    assert "productioninfile" not in sql
    assert "wc.machinename AS workcentre_name" in sql
    assert "wc.machineid = ANY(%s)" in sql and "op.sctstatus = %s" in sql
    assert params == [["M-01"], 1, 7]


def test_execution_task_listing_requires_authorized_machine_scope():
    repo, statements = _repo_with_tables({"productionoutfile", "workcentre"})
    with pytest.raises(ValueError, match="authorized machine scope"):
        repo.order_rows({"tasks_only": True})
