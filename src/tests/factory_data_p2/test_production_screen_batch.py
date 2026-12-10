"""Batched Production-screen reads (Complete Dataset performance fix).

The batched SQL was validated against the per-shift SQL on the real FactoryDB
database (HMC-2, 2025-03-11, plain and look-back shifts: identical rows). These
tests pin the parameter contract and the service-side batching/alignment.
"""
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from factory_data import production_screen
from factory_data.machine_config import MachineConfig
from factory_data.postgres_repository import PostgresRepository
from factory_data.window import TimeWindow

M = MachineConfig(machine_id="_M01", machine_name="HMC", group_id=1, brand_id=1, history_type=1,
                  time_calculation_type=1, ignore_alarms=False, pwr_max=0, opr_max=0, cut_max=0,
                  dt_classification_type=0, enabled=True)


def _flat(c):
    from psycopg2 import sql as psql
    if isinstance(c, psql.Composed):
        return "".join(_flat(x) for x in c.seq)
    if isinstance(c, psql.SQL):
        return c.string
    if isinstance(c, psql.Identifier):
        return '"x"'
    return str(c)


def _capturing_repo(rows=()):
    captured = []
    repo = PostgresRepository.__new__(PostgresRepository)
    repo._q = lambda q, p=(): captured.append((q, list(p))) or list(rows)
    repo._settings = SimpleNamespace(frequency_seconds=2, max_diff_part_count=100)
    return repo, captured


def _placeholders(q):
    return len(re.findall(r"(?<!%)%s", _flat(q).replace("%%", "")))


def test_batch_sql_placeholders_match_parameters_with_and_without_views(monkeypatch):
    monkeypatch.setattr(PostgresRepository, "settings", property(lambda self: self._settings))
    repo, captured = _capturing_repo()
    d = datetime(2025, 3, 11)
    shifts = [{"window": TimeWindow(d, d.replace(hour=7)), "shift_end": d.replace(hour=7),
               "counter_lookback_start": d - timedelta(days=5)},
              {"window": TimeWindow(d.replace(hour=7), d + timedelta(days=1)), "shift_end": d + timedelta(days=1)}]
    for views in ([], [date(2025, 3, 8), date(2025, 3, 11)]):
        captured.clear()
        assert repo.production_screen_rows_batch(M, shifts, known_views=views) == [[], []]
        q, params = captured[0]
        assert _placeholders(q) == len(params)
        assert "MATERIALIZED" in _flat(q)


def test_batch_rows_are_routed_to_their_shift(monkeypatch):
    monkeypatch.setattr(PostgresRepository, "settings", property(lambda self: self._settings))
    row = lambda k: (k, "_M01", "P", "1", "W", "60", datetime(2025, 3, 11, 8), datetime(2025, 3, 11, 9),
                     timedelta(hours=1), 1, 1, 10, 0)
    repo, _ = _capturing_repo(rows=[row(1), row(1), row(0)])
    d = datetime(2025, 3, 11)
    w = {"window": TimeWindow(d, d.replace(hour=7)), "shift_end": d.replace(hour=7)}
    out = repo.production_screen_rows_batch(M, [w, w], known_views=[])
    assert [len(x) for x in out] == [1, 2]
    assert out[1][0]["runningtime"] == 10 and out[1][0]["machine_id"] == "_M01"


def test_existence_batch_is_one_statement_aligned_with_windows():
    repo, captured = _capturing_repo(rows=[(1, True), (2, False)])
    d = datetime(2025, 3, 11)
    ws = [TimeWindow(d, d.replace(hour=7)), TimeWindow(d.replace(hour=7), d.replace(hour=15))]
    assert repo.history_rows_exist_many("_M01", ws) == [True, False]
    assert len(captured) == 1 and _placeholders(captured[0][0]) == len(captured[0][1])


class _BatchRepo:
    """Batched API implemented with the per-shift semantics, counting calls."""
    def __init__(self):
        self.batch_calls, self.exist_calls, self.lookbacks = 0, 0, []

    def production_screen_rows_batch(self, m, shifts, known_views=None):
        self.batch_calls += 1
        self.lookbacks += [s.get("counter_lookback_start") for s in shifts]
        return [[{"start": s["window"].start}] for s in shifts]

    def history_rows_exist_many(self, machine_id, windows):
        self.exist_calls += 1
        return [w.start.day % 2 == 0 for w in windows]


def test_fetch_batches_by_days_and_keeps_first_shift_lookback(monkeypatch):
    monkeypatch.setattr(production_screen, "BATCH_DAYS", 3)
    shift = lambda sid, day, h0, h1: SimpleNamespace(
        shift_id=sid, start=datetime.combine(day, datetime.min.time()) + timedelta(hours=h0),
        end=datetime.combine(day, datetime.min.time()) + timedelta(hours=h1),
        window=lambda: TimeWindow(datetime.combine(day, datetime.min.time()) + timedelta(hours=h0),
                                  datetime.combine(day, datetime.min.time()) + timedelta(hours=h1)))
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(7)]
    day_windows = [(d, [shift(3, d, 0, 7), shift(1, d, 7, 15), shift(2, d, 15, 24)]) for d in days]
    repo = _BatchRepo()
    out = production_screen._fetch_shift_sources(repo, M, day_windows, [])
    assert repo.batch_calls == 3 and repo.exist_calls == 3          # 7 days / 3-day batches
    assert len(out) == 21
    first = day_windows[1][1][0]
    rows, exists = out[(days[1], 3, first.start)]
    assert rows == [{"start": first.start}] and exists is True     # 2025-03-02 -> even day
    # FactoryDB PartCountController: the main query reads only the shift window (no look-back) ...
    assert repo.lookbacks.count(None) == 21


def test_first_shift_lookback_replaces_only_the_first_row():
    """... and the first shift of each day then runs the 5-previous-day look-back, which REPLACES row 0."""
    shift = lambda sid, day, h0, h1: SimpleNamespace(
        shift_id=sid, start=datetime.combine(day, datetime.min.time()) + timedelta(hours=h0),
        end=datetime.combine(day, datetime.min.time()) + timedelta(hours=h1),
        window=lambda: TimeWindow(datetime.combine(day, datetime.min.time()) + timedelta(hours=h0),
                                  datetime.combine(day, datetime.min.time()) + timedelta(hours=h1)))

    class Repo(_BatchRepo):
        calls = []

        def production_screen_rows_batch(self, m, shifts, known_views=None):
            return [[{"start": s["window"].start, "n": 1}, {"start": s["window"].start, "n": 2}] for s in shifts]

        def production_screen_lookback_row(self, m, day_start, first):
            self.calls.append(day_start)
            return {"start": day_start - timedelta(days=1), "n": 0} if day_start.day == 2 else None

    days = [date(2025, 3, 1), date(2025, 3, 2)]
    day_windows = [(d, [shift(1, d, 7, 15), shift(2, d, 15, 24)]) for d in days]
    repo = Repo()
    out = production_screen._fetch_shift_sources(repo, M, day_windows, [])
    assert repo.calls == [day_windows[0][1][0].start, day_windows[1][1][0].start]     # first shift of each day
    first_day2 = out[(days[1], 1, day_windows[1][1][0].start)][0]
    assert [r["n"] for r in first_day2] == [0, 2]                  # row 0 replaced, not added
    assert [r["n"] for r in out[(days[0], 1, day_windows[0][1][0].start)][0]] == [1, 2]   # no match: unchanged
    assert [r["n"] for r in out[(days[1], 2, day_windows[1][1][1].start)][0]] == [1, 2]   # later shifts untouched
