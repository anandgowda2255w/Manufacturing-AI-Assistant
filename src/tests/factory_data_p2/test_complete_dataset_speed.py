"""Complete-dataset questions (20 Nov 2026): production asked "does the daily view exist" once per production day
(5,075 catalog queries), comparisons re-counted every stored day a week at a time against raw history, and days
before a machine's first record were counted too. Same answers, far fewer queries."""
from datetime import date, datetime, timedelta

from factory_data.aggregates import AggregatedRepository, verify_days_limit
from factory_data import production_screen
from tests.factory_data_p2.test_aggregates import Inner, MemoryStore, M, window


# --- daily-view existence is cached per day --------------------------------------------------------------------
def test_view_existence_is_asked_once_per_day_whatever_the_window():
    inner, asked = Inner(), []
    inner.existing_views = lambda mid, days: asked.append(list(days)) or [d for d in days if d.day % 2]
    r = AggregatedRepository(inner, MemoryStore())
    w1, w2 = window(date(2025, 3, 1), date(2025, 3, 10)), window(date(2025, 3, 5), date(2025, 3, 20))
    first = r.existing_views("_M01", w1.days())
    second = r.existing_views("_M01", w2.days())            # overlaps w1: only the new days are asked
    assert first == [d for d in w1.days() if d.day % 2] and second == [d for d in w2.days() if d.day % 2]
    assert asked[0] == list(w1.days()) and asked[1] == [d for d in w2.days() if d not in w1.days()]
    r.existing_views("_M01", w1.days() + w2.days())         # everything known: no query
    assert len(asked) == 2


def test_recent_days_stay_live_and_old_days_are_kept_an_hour(monkeypatch):
    import factory_data.aggregates as ag
    inner, asked = Inner(), []
    inner.existing_views = lambda mid, days: asked.append(list(days)) or list(days)
    r = AggregatedRepository(inner, MemoryStore())
    today, old = datetime.now().date(), date(2025, 3, 1)
    clock = [1000.0]
    monkeypatch.setattr(ag.time, "time", lambda: clock[0])
    r.existing_views("_M01", [old, today])
    clock[0] += AggregatedRepository._LIVE_MEMO_TTL + 1     # the live day expired, the old day did not
    r.existing_views("_M01", [old, today])
    assert asked[1] == [today]
    clock[0] += AggregatedRepository._VIEW_DAY_TTL           # an hour later the old day is asked again
    r.existing_views("_M01", [old])
    assert asked[-1] == [old]


def test_view_lookup_skips_days_before_the_first_record():
    # 23 Nov 2026: a complete-dataset alarm question looked up 1,413 view names for each of 37 machines, most of
    # them recorded only since June 2026 - those days cannot have views, so they are answered without a query
    inner, asked = Inner(), []
    inner.machine_history_bounds = lambda mid: {"status": "OK", "min": datetime(2025, 3, 10)}   # first row at midnight
    inner.existing_views = lambda mid, days: asked.append(list(days)) or list(days)
    r = AggregatedRepository(inner, MemoryStore())
    days = window(date(2025, 3, 1), date(2025, 3, 20)).days()
    got = r.existing_views("_M01", days)
    assert asked == [[d for d in days if d >= date(2025, 3, 9)]]   # 9 Mar's view includes 10 Mar 00:00: still asked
    assert got == [d for d in days if d >= date(2025, 3, 9)]
    r.existing_views("_M01", days)                                  # all answered from the per-day cache
    assert len(asked) == 1


def test_view_lookup_asks_every_day_when_the_first_record_is_unknown():
    inner, asked = Inner(), []
    inner.machine_history_bounds = lambda mid: (_ for _ in ()).throw(RuntimeError("db down"))
    inner.existing_views = lambda mid, days: asked.append(list(days)) or list(days)
    r = AggregatedRepository(inner, MemoryStore())
    days = window(date(2025, 3, 1), date(2025, 3, 5)).days()
    assert r.existing_views("_M01", days) == list(days) and asked == [list(days)]


# --- days before the first record are never counted -------------------------------------------------------------
def test_days_before_the_first_record_are_known_empty_without_a_query():
    inner, counted = Inner(), []
    inner.machine_history_bounds = lambda mid: {"status": "OK", "min": datetime(2025, 3, 10, 8)}
    inner.day_fingerprints = lambda mid, days: counted.extend(days) or {d: (5, None) for d in days}
    r = AggregatedRepository(inner, MemoryStore())
    days = [date(2025, 3, 1) + timedelta(days=i) for i in range(15)]
    got = r._current_fingerprints("_M01", days)
    # day d covers [d, d + 1 day]: 9 Mar ends at 10 Mar 00:00, before the first record at 08:00 - empty too
    assert all(got[d] == (0, None) for d in days if d <= date(2025, 3, 9))
    assert counted == [d for d in days if d >= date(2025, 3, 10)]


# --- stored shifts of a long question are re-checked like stored days of a long window --------------------------
def _shift_repo(stored_days, request_days):
    inner, counted = Inner(), []
    inner.day_fingerprints = lambda mid, days: counted.extend(days) or {d: (10, None) for d in days}
    inner.machine_history_bounds = lambda mid: {"status": "OK", "min": datetime(2024, 1, 1)}
    store = MemoryStore()
    r = AggregatedRepository(inner, store)
    key = r._bundle_key(M)
    for d, rows in stored_days.items():
        store.days[("_M01", d, key)] = ({}, (rows, None))
    stored = {(datetime.combine(d, datetime.min.time()) + timedelta(hours=7),
               datetime.combine(d, datetime.min.time()) + timedelta(hours=15)): ([["r"]], True) for d in stored_days}
    long_window = bool(request_days and request_days > verify_days_limit())
    r._drop_stale_shifts(M, stored, long_window=long_window)
    return counted


def test_a_week_of_shifts_of_a_long_question_re_counts_only_days_stored_empty():
    days = {date(2025, 3, 1) + timedelta(days=i): (0 if i == 3 else 10) for i in range(7)}
    counted = _shift_repo(days, request_days=verify_days_limit() + 1)
    assert counted == [date(2025, 3, 4)]


def test_a_short_question_still_re_counts_every_stored_day():
    days = {date(2025, 3, 1) + timedelta(days=i): 10 for i in range(7)}
    counted = _shift_repo(days, request_days=7)
    assert set(days) <= set(counted)


def test_the_production_fetch_tells_the_cache_how_long_the_question_is():
    seen = {}

    class Repo:
        def production_screen_rows_batch(self, m, shifts, known_views=None, request_days=None):
            seen["request_days"] = request_days
            return [[] for _ in shifts]

        def history_rows_exist_many(self, mid, windows):
            return [False for _ in windows]

    specs = [((date(2025, 3, 1) + timedelta(days=i), "A", None),
              {"window": window(date(2025, 3, 1) + timedelta(days=i), date(2025, 3, 2) + timedelta(days=i))})
             for i in range(30)]
    production_screen._fetch_main_rows(Repo(), M, specs, None)
    assert seen["request_days"] == 30


# --- the counter look-back reads its view days once per question -------------------------------------------------
def test_the_counter_look_back_checks_daily_views_once_for_the_whole_question():
    asked, used = [], []

    class Repo:
        PART_COUNT_LOOKBACK_DAYS = 5

        def existing_views(self, mid, days):
            asked.append(list(days))
            return [d for d in days if d.day % 2]

        def production_screen_lookback_row(self, m, day_start, first, known_views=None):
            used.append(known_views)
            return None

    specs = [((date(2025, 3, 10) + timedelta(days=i), "A", None),
              {"window": window(date(2025, 3, 10) + timedelta(days=i), date(2025, 3, 11) + timedelta(days=i)),
               "counter_lookback_start": datetime(2025, 3, 5)}) for i in range(10)]
    out = {key: ([{"tpct": 1}], True) for key, _ in specs}
    production_screen._apply_counter_lookback(Repo(), M, specs, out)
    assert len(asked) == 1 and len(used) == 10 and all(u is not None for u in used)
    assert min(asked[0]) == date(2025, 3, 5) and max(asked[0]) == date(2025, 3, 18)
