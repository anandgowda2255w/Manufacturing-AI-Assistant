"""Connection policy unit tests; no PostgreSQL server is contacted."""
import sys
import types

import pytest

from backend import database


class Cursor:
    def __init__(self, database_name):
        self.database_name = database_name
        self.last = None
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, sql, params=None): self.last = sql
    def fetchone(self): return (self.database_name,)


class Connection:
    def __init__(self, database_name):
        self.database_name = database_name
        self.readonly = None
        self.closed = False
    def set_session(self, *, readonly, autocommit):
        self.readonly = readonly
        assert autocommit is False
    def cursor(self): return Cursor(self.database_name)
    def commit(self): pass
    def close(self): self.closed = True


def test_database_connection_is_read_only_and_must_name_factory_data(monkeypatch):
    conn = Connection("factory")
    driver = types.SimpleNamespace(connect=lambda *_a, **_kw: conn)
    monkeypatch.setitem(sys.modules, "psycopg2", driver)
    monkeypatch.setenv("MFGAI_FACTORY_DSN", "test-only-dsn")
    assert database.get_connection() is conn
    assert conn.readonly is True and not conn.closed


def test_wrong_database_identity_is_closed_and_rejected(monkeypatch):
    conn = Connection("mfgai_app")
    driver = types.SimpleNamespace(connect=lambda *_a, **_kw: conn)
    monkeypatch.setitem(sys.modules, "psycopg2", driver)
    monkeypatch.setenv("MFGAI_FACTORY_DSN", "test-only-dsn")
    with pytest.raises(RuntimeError, match="database is unavailable"):
        database.get_connection()
    assert conn.closed


def test_writable_connection_must_be_explicit(monkeypatch):
    conn = Connection("factory")
    driver = types.SimpleNamespace(connect=lambda *_a, **_kw: conn)
    monkeypatch.setitem(sys.modules, "psycopg2", driver)
    monkeypatch.setenv("MFGAI_FACTORY_DSN", "test-only-dsn")
    database.get_connection(readonly=False)
    assert conn.readonly is False
