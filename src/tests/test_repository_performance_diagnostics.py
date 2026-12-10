"""Safe query timing, timeout classification, and read-transaction cleanup."""
import logging
import threading

import pytest

from factory_data.errors import SourceTimeout
from factory_data.postgres_repository import PostgresRepository, query_profile


class _Cursor:
    def __init__(self, rows=(), error=None):
        self.rows = rows
        self.error = error
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params):
        self.calls += 1
        if self.error:
            raise self.error

    def fetchall(self):
        return self.rows


class _Connection:
    closed = 0

    def __init__(self, cursor):
        self._cursor = cursor
        self.rollbacks = 0

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rollbacks += 1


def _repository(conn):
    repo = PostgresRepository.__new__(PostgresRepository)
    repo._conn = conn
    repo._connect = None
    repo._query_lock = threading.RLock()
    return repo


def test_query_timing_separates_execute_and_fetch_and_logs_no_parameters(caplog):
    cursor = _Cursor(rows=[(1,), (2,)])
    conn = _Connection(cursor)
    repo = _repository(conn)

    with caplog.at_level(logging.DEBUG, logger="factory_data.postgres_repository"):
        assert repo._q("SELECT %s", ("private-value",)) == [(1,), (2,)]

    message = next(record.message for record in caplog.records if "FactoryDB query timing:" in record.message)
    assert "connection_acquire_ms=" in message
    assert "sql_execute_ms=" in message
    assert "fetch_ms=" in message
    assert "rows=2" in message
    assert "private-value" not in message
    assert conn.rollbacks >= 1


def test_statement_timeout_is_not_retried_and_rolls_back():
    class QueryCanceled(Exception):
        pgcode = "57014"

    cursor = _Cursor(error=QueryCanceled("canceling statement due to statement timeout"))
    conn = _Connection(cursor)
    repo = _repository(conn)

    with pytest.raises(SourceTimeout):
        repo._q("SELECT pg_sleep(%s)", (60,))

    assert cursor.calls == 1
    assert conn.rollbacks >= 1


def test_tool_profile_aggregates_operation_counts_and_stage_times(caplog):
    cursor = _Cursor(rows=[(1,)])
    conn = _Connection(cursor)
    repo = _repository(conn)

    with caplog.at_level(logging.INFO, logger="factory_data.postgres_repository"):
        with query_profile("compare_machine_analytics") as stats:
            repo._q("SELECT %s", ("not-logged",))

    assert stats["calls"] == 1
    assert stats["operations"] == {"test_tool_profile_aggregates_operation_counts_and_stage_times": 1}
    line = next(record.message for record in caplog.records if "FactoryDB SQL profile" in record.message)
    assert "tool=compare_machine_analytics" in line
    assert "calls=1" in line
    assert "connection_ms=" in line and "execute_ms=" in line and "fetch_ms=" in line
    assert "not-logged" not in line
