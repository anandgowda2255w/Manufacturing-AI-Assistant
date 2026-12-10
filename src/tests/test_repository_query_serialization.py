"""A shared repository connection must not have overlapping transactions."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time

from factory_data.postgres_repository import PostgresRepository
from factory_data.settings import FactorySettings


class _SharedConnection:
    closed = 0

    def __init__(self):
        self._state_lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def cursor(self):
        return _Cursor(self)

    def rollback(self):
        pass


class _Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, _sql, params):
        with self.connection._state_lock:
            self.connection.active += 1
            self.connection.max_active = max(self.connection.max_active, self.connection.active)
        try:
            self.value = params[0]
            time.sleep(0.01)
        finally:
            with self.connection._state_lock:
                self.connection.active -= 1

    def fetchall(self):
        return [(self.value,)]


def test_queries_on_shared_connection_are_serialized_through_rollback():
    conn = _SharedConnection()
    settings = FactorySettings(frequency_seconds=5, max_diff_part_count=100, oee_perf_calc=0)
    repo = PostgresRepository(conn, settings)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda value: repo._q("SELECT %s", (value,)), range(16)))

    assert results == [[(value,)] for value in range(16)]
    assert conn.max_active == 1
