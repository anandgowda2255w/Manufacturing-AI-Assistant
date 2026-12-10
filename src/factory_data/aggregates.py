"""Persistent MFGAI aggregates of FactoryDB daily-view results (PostgreSQL schema ``mfgai_app``).

Why: this FactoryDB database has no materialized history - its daily views exist only for days without
samples and there are no TimescaleDB continuous aggregates. Evaluating FactoryDB's CreateMachineView SELECT
inline costs ~0.6 s per machine-day, so long periods would take minutes per analytic. For every CLOSED day
(older than the machine's newest recorded day) the fleet job ``scripts/aggregate_fleet.py`` stores the
additive aggregates of that day's view rows (``PostgresRepository.view_day_bundles``) in
``mfgai_app.agg_view_day`` and each shift's production-screen rows in ``mfgai_app.agg_shift_production``.
Window results are sums of per-day rows - equal to the whole-window FactoryDB queries (verified on real
HMC-2 rows); setup episodes are merged across midnight. Partial and open days are still read live.

Storage needs a writable MFGAI role (``MFGAI_APP_DSN``); FactoryDB itself stays read-only. Without it the
application keeps its direct/inline behaviour and refuses ranges it cannot compute in time.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from . import connection_policy
from .errors import SourceInvalidConfiguration, SourceRangeNeedsDailyViews, classify
from .repository import CounterDiagnostics, SopRow, TimePartCount
from .window import TimeWindow
import logging

_log = logging.getLogger(__name__)

BUNDLE_VERSION = 1
# 2: production-screen rows follow FactoryDB's PartCountController exactly (shift rows grouped from the shift start;
#    the first-shift look-back replaces the first row afterwards) - version-1 rows dropped the day's first part.
# 3: the SQL queries no longer read the look-back days at all - the scheduled job still passed the look-back into
#    them, so version-2 stored rows kept dropping the first shift's first part (NOVA-02 20 Nov 2026: 220, not 221).
SHIFT_VERSION = 3
# View days computed on demand inside one request (beyond this, the fleet aggregation job must run).
ON_DEMAND_DAYS = 45
CHUNK_DAYS = 30
_NULL_KEY = "__null__"
# FactoryDB's production-screen counter look-back: a shift on day s reads raw rows of days s-5 .. s+1.
COUNTER_LOOKBACK_DAYS = 5
# Request-time freshness: stored days of a window up to this many are re-fingerprinted on every request
# (about 1 s per 30 days); longer windows re-check only days stored as empty. MFGAI_AGG_VERIFY_DAYS overrides.
VERIFY_DAYS_DEFAULT = 62


def verify_days_limit() -> int:
    try:
        return max(0, min(int(os.environ.get("MFGAI_AGG_VERIFY_DAYS", VERIFY_DAYS_DEFAULT)), 400))
    except (TypeError, ValueError):
        return VERIFY_DAYS_DEFAULT


# -- bundle <-> agg_view_day row ---------------------------------------------------------------------------
def _key(v):
    return _NULL_KEY if v is None else str(v)


def _unkey(k):
    return None if k == _NULL_KEY else k


_SCALARS = {"rows": "view_rows", "tpt": "tpt_samples", "tct": "tct_seconds", "tpcty": "tpct_yield",
            "d_ok": "diag_ok", "d_neg": "diag_negative", "d_big": "diag_too_large", "d_null": "diag_null",
            "setup_isl": "setup_islands"}
_INT_COLS = {"view_rows", "diag_ok", "diag_negative", "diag_too_large", "diag_null", "setup_islands"}


def bundle_to_record(rows: List[list]) -> Dict[str, Any]:
    """One day's bundle rows ([kind, k1..k5, v1, t1, t2]) -> the agg_view_day columns."""
    rec: Dict[str, Any] = {c: 0 for c in _INT_COLS}
    rec.update({"tpt_samples": Decimal(0), "tct_seconds": Decimal(0), "tpct_yield": Decimal(0),
                "first_status": None, "first_code": None, "last_status": None, "last_code": None,
                "status_samples": {}, "downtime_code_samples": {}, "alarm_records": {}, "program_parts": []})
    for kind, k1, k2, k3, k4, k5, v1, t1, t2 in rows:
        if kind in _SCALARS:
            col = _SCALARS[kind]
            rec[col] = int(v1 or 0) if col in _INT_COLS else Decimal(v1 or 0)
        elif kind == "status":
            rec["status_samples"][_key(k1)] = str(v1)
        elif kind == "code12":
            rec["downtime_code_samples"][_key(k1)] = str(v1)
        elif kind == "alarm":
            rec["alarm_records"][_key(k1)] = [int(v1), t1.isoformat(), t2.isoformat()]
        elif kind == "sop":
            rec["program_parts"].append([k1, k2, k3, k4, k5, str(v1)])
        elif kind in ("first", "last"):
            rec[kind + "_status"], rec[kind + "_code"] = k1, k2
    return rec


def _row(kind, v=None, k1=None, k2=None, k3=None, k4=None, k5=None, t1=None, t2=None):
    return [kind, k1, k2, k3, k4, k5, None if v is None else Decimal(str(v)), t1, t2]


def record_to_bundle(rec: Dict[str, Any]) -> List[list]:
    """agg_view_day columns -> the bundle rows the combining logic reads (an empty view day -> [])."""
    if not int(rec.get("view_rows") or 0):
        return []
    out = [_row(kind, rec[col]) for kind, col in _SCALARS.items()]
    out += [_row("first", k1=rec["first_status"], k2=rec["first_code"]),
            _row("last", k1=rec["last_status"], k2=rec["last_code"])]
    out += [_row("status", v, _unkey(k)) for k, v in (rec.get("status_samples") or {}).items()]
    out += [_row("code12", v, _unkey(k)) for k, v in (rec.get("downtime_code_samples") or {}).items()]
    out += [_row("alarm", n, _unkey(k), t1=datetime.fromisoformat(a), t2=datetime.fromisoformat(b))
            for k, (n, a, b) in (rec.get("alarm_records") or {}).items()]
    out += [_row("sop", v, k1, k2, k3, k4, k5) for k1, k2, k3, k4, k5, v in (rec.get("program_parts") or [])]
    return out


def _jsonable(v):
    if isinstance(v, Decimal):
        return {"$d": str(v)}
    if isinstance(v, datetime):
        return {"$t": v.isoformat()}
    if isinstance(v, date):
        return {"$day": v.isoformat()}
    if isinstance(v, timedelta):
        return {"$td": v.total_seconds()}
    raise TypeError(type(v).__name__)


def _from_json(o):
    if "$d" in o:
        return Decimal(o["$d"])
    if "$t" in o:
        return datetime.fromisoformat(o["$t"])
    if "$day" in o:
        return date.fromisoformat(o["$day"])
    if "$td" in o:
        return timedelta(seconds=o["$td"])
    return o


_VIEW_DAY_COLS = ("view_rows", "tpt_samples", "tct_seconds", "tpct_yield", "diag_ok", "diag_negative",
                  "diag_too_large", "diag_null", "setup_islands", "first_status", "first_code", "last_status",
                  "last_code", "status_samples", "downtime_code_samples", "alarm_records", "program_parts")
_JSON_COLS = {"status_samples", "downtime_code_samples", "alarm_records", "program_parts"}


def _copy_rows(rows):
    return [dict(r) if isinstance(r, dict) else r for r in rows] if isinstance(rows, list) else rows


class _TextCache:
    """Thread-safe LRU of decoded stored rows keyed by row identity and validated by the row's computed_at; bounded
    by the stored JSON size (MFGAI_SHIFT_CACHE_MB of JSON text, default 128; 0 disables)."""

    def __init__(self):
        from collections import OrderedDict
        self._d, self._size, self._lock = OrderedDict(), 0, threading.Lock()

    @staticmethod
    def _limit() -> int:
        try:
            return max(0, int(os.environ.get("MFGAI_SHIFT_CACHE_MB", "128"))) * 1024 * 1024
        except ValueError:
            return 128 * 1024 * 1024

    def get(self, k, stamp):
        with self._lock:
            hit = self._d.get(k)
            if hit is None or hit[0] != stamp:
                return None
            self._d.move_to_end(k)
            return hit[1]

    def put(self, k, stamp, value, size):
        limit = self._limit()
        if not limit or size > limit:
            return
        with self._lock:
            old = self._d.pop(k, None)
            if old is not None:
                self._size -= old[2]
            self._d[k] = (stamp, value, size)
            self._size += size
            while self._size > limit and self._d:
                _, (_, _, sz) = self._d.popitem(last=False)
                self._size -= sz


_SHIFT_TEXT_CACHE = _TextCache()


class PgAggregateStore:
    """mfgai_app tables through a writable MFGAI connection (never the FactoryDB read-only role)."""

    def __init__(self, connect: Callable):
        self._connect, self._conn, self._lock = connect, None, threading.Lock()

    def _run(self, fn):
        with self._lock:
            for attempt in (0, 1):
                try:
                    if self._conn is None or getattr(self._conn, "closed", 0):
                        self._conn = self._connect()
                    with self._conn.cursor() as cur:
                        out = fn(cur)
                    self._conn.commit()
                    return out
                except Exception as exc:
                    try:
                        if self._conn is not None:
                            self._conn.rollback()
                    except Exception:
                        _log.debug("Rolling back the read-only transaction failed", exc_info=True)
                    err = classify(exc)
                    if attempt == 0 and err.category == "SERVER_UNREACHABLE":
                        self._conn = None
                        continue
                    raise err from exc

    def get_bundles(self, machine_id: str, days: Sequence[date], key: str) -> Dict[date, List[list]]:
        if not days:
            return {}

        def q(cur):
            cur.execute("SELECT view_day, " + ", ".join(_VIEW_DAY_COLS) + " FROM mfgai_app.agg_view_day "
                        "WHERE machine_id = %s AND calc_key = %s AND state = 'complete' AND view_day = ANY(%s)",
                        (machine_id, key, list(days)))
            return cur.fetchall()
        return {r[0]: record_to_bundle(dict(zip(_VIEW_DAY_COLS, r[1:]))) for r in self._run(q)}

    def put_bundles(self, machine_id: str, bundles: Dict[date, List[list]], key: str,
                    fingerprints: Optional[Dict[date, tuple]] = None) -> None:
        if not bundles:
            return
        from psycopg2.extras import Json
        cols = ("machine_id", "view_day", "calc_key", "state", "source_rows", "source_max_ts") + _VIEW_DAY_COLS
        sql = ("INSERT INTO mfgai_app.agg_view_day (" + ", ".join(cols) + ", error, computed_at) VALUES (" +
               ", ".join(["%s"] * len(cols)) + ", NULL, now()) ON CONFLICT (machine_id, view_day, calc_key) "
               "DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols[3:]) +
               ", error = NULL, computed_at = now()")
        rows = []
        for d, b in bundles.items():
            rec, fp = bundle_to_record(b), (fingerprints or {}).get(d, (None, None))
            rows.append((machine_id, d, key, "complete", fp[0], fp[1]) +
                        tuple(Json(rec[c], dumps=lambda o: json.dumps(o, default=_jsonable)) if c in _JSON_COLS
                              else rec[c] for c in _VIEW_DAY_COLS))
        self._run(lambda cur: cur.executemany(sql, rows))

    def mark_failed(self, machine_id: str, days: Iterable[date], key: str, error: str) -> None:
        """Record a failed day without overwriting an earlier complete result."""
        sql = ("INSERT INTO mfgai_app.agg_view_day (machine_id, view_day, calc_key, state, error) "
               "VALUES (%s, %s, %s, 'failed', %s) ON CONFLICT (machine_id, view_day, calc_key) DO UPDATE SET "
               "error = EXCLUDED.error, computed_at = now() WHERE mfgai_app.agg_view_day.state = 'failed'")
        self._run(lambda cur: cur.executemany(sql, [(machine_id, d, key, error[:500]) for d in days]))

    def fingerprints(self, machine_id: str, key: str) -> Dict[date, tuple]:
        def q(cur):
            cur.execute("SELECT view_day, source_rows, source_max_ts FROM mfgai_app.agg_view_day "
                        "WHERE machine_id = %s AND calc_key = %s AND state = 'complete'", (machine_id, key))
            return cur.fetchall()
        return {r[0]: (r[1], r[2]) for r in self._run(q)}

    def get_shifts(self, machine_id: str, windows: Sequence[TimeWindow], key: str) -> Dict[tuple, tuple]:
        """{(shift_start, shift_end): (interval_rows, history_exists)} for the stored windows, one query."""
        if not windows:
            return {}

        # Stored interval rows are large (~94 KB of JSON per shift, ~3 MB per machine-week), so their text is kept in
        # a process-wide cache validated by computed_at: a small first query returns each row's computed_at, and the
        # big column is fetched only for rows not cached or rewritten since (measured 2026-11-12: a fleet week moved
        # ~75-125 MB from mfgai_app on every production question).
        def stamps(cur):
            cur.execute("SELECT s.shift_start, s.shift_end, s.computed_at, s.history_exists "
                        "FROM mfgai_app.agg_shift_production s JOIN unnest(%s::timestamp[], %s::timestamp[]) "
                        "AS w(ws, we) ON s.shift_start = w.ws AND s.shift_end = w.we "
                        "WHERE s.machine_id = %s AND s.calc_key = %s",
                        ([w.start for w in windows], [w.end for w in windows], machine_id, key))
            return cur.fetchall()
        meta = self._run(stamps)
        cache = _SHIFT_TEXT_CACHE
        decoded, need = {}, []
        for s, e, at, _ in meta:
            hit = cache.get((machine_id, key, s, e), at)
            if hit is None:
                need.append((s, e))
            else:
                decoded[(s, e)] = hit
        if need:
            def q(cur):
                cur.execute("SELECT s.shift_start, s.shift_end, s.interval_rows::text, s.computed_at "
                            "FROM mfgai_app.agg_shift_production s JOIN unnest(%s::timestamp[], %s::timestamp[]) "
                            "AS w(ws, we) ON s.shift_start = w.ws AND s.shift_end = w.we "
                            "WHERE s.machine_id = %s AND s.calc_key = %s",
                            ([s for s, _ in need], [e for _, e in need], machine_id, key))
                return cur.fetchall()
            for s, e, text, at in self._run(q):
                rows = json.loads(text, object_hook=_from_json)
                decoded[(s, e)] = rows
                cache.put((machine_id, key, s, e), at, rows, len(text))
        # callers annotate rows (e.g. row["date"] = ...): hand out per-row copies; values are immutable scalars
        return {(s, e): (_copy_rows(decoded[(s, e)]), bool(x)) for s, e, _, x in meta if (s, e) in decoded}

    def get_shift_flags(self, machine_id: str, windows: Sequence[TimeWindow], key: str) -> Dict[tuple, tuple]:
        """{(shift_start, shift_end): (None, history_exists)} for the stored windows - presence only, without the
        large interval rows (for callers that only ask whether a shift is stored / has history)."""
        if not windows:
            return {}

        def q(cur):
            cur.execute("SELECT s.shift_start, s.shift_end, s.history_exists "
                        "FROM mfgai_app.agg_shift_production s JOIN unnest(%s::timestamp[], %s::timestamp[]) "
                        "AS w(ws, we) ON s.shift_start = w.ws AND s.shift_end = w.we "
                        "WHERE s.machine_id = %s AND s.calc_key = %s",
                        ([w.start for w in windows], [w.end for w in windows], machine_id, key))
            return cur.fetchall()
        return {(r[0], r[1]): (None, bool(r[2])) for r in self._run(q)}

    def put_shifts(self, machine_id: str, items: Sequence[tuple], key: str) -> None:
        if not items:
            return
        sql = ("INSERT INTO mfgai_app.agg_shift_production (machine_id, shift_start, shift_end, calc_key, "
               "history_exists, interval_rows, computed_at) VALUES (%s, %s, %s, %s, %s, %s::jsonb, now()) "
               "ON CONFLICT (machine_id, shift_start, shift_end, calc_key) DO UPDATE SET "
               "history_exists = EXCLUDED.history_exists, interval_rows = EXCLUDED.interval_rows, computed_at = now()")
        self._run(lambda cur: cur.executemany(sql, [
            (machine_id, w.start, w.end, key, bool(e), json.dumps(rows, default=_jsonable)) for w, rows, e in items]))

    # Session-level advisory lock held by a running aggregation job (released when its connection closes, so a
    # killed job releases it too).
    JOB_LOCK_ID = 0x0C05A6_01

    def try_job_lock(self) -> bool:
        """True when this process now holds the aggregation job lock (no other run is in progress)."""
        def q(cur):
            cur.execute("SELECT pg_try_advisory_lock(%s)", (self.JOB_LOCK_ID,))
            return bool(cur.fetchone()[0])
        return self._run(q)

    def abandon_dead_runs(self) -> int:
        """Close runs left 'running' by a killed job. Call only while holding the job lock."""
        def q(cur):
            # status CHECK allows running/succeeded/partial/failed: record the abandonment in detail
            cur.execute("UPDATE mfgai_app.agg_job_run SET status = 'failed', finished_at = now(), "
                        "detail = jsonb_build_object('abandoned', 'process ended before the run finished') "
                        "WHERE status = 'running'")
            return cur.rowcount
        return self._run(q)

    def start_run(self, mode: str) -> int:
        def q(cur):
            cur.execute("INSERT INTO mfgai_app.agg_job_run (mode) VALUES (%s) RETURNING run_id", (mode,))
            return cur.fetchone()[0]
        return self._run(q)

    FULL_VERIFY_MARK = "_verify_all"

    def last_full_verify(self):
        """When the last successful fleet-wide --verify-all run finished (None if never)."""
        def q(cur):
            cur.execute("SELECT max(finished_at) FROM mfgai_app.agg_job_run "
                        "WHERE status = 'succeeded' AND detail ? %s", (self.FULL_VERIFY_MARK,))
            row = cur.fetchone()
            return row[0] if row else None
        return self._run(q)

    def finish_run(self, run_id: int, status: str, counts: Dict[str, int], detail: Dict[str, Any]) -> None:
        self._run(lambda cur: cur.execute(
            "UPDATE mfgai_app.agg_job_run SET finished_at = now(), status = %s, machines_total = %s, "
            "machines_ok = %s, machines_failed = %s, days_computed = %s, shifts_computed = %s, detail = %s::jsonb "
            "WHERE run_id = %s",
            (status, counts.get("machines_total", 0), counts.get("machines_ok", 0), counts.get("machines_failed", 0),
             counts.get("days_computed", 0), counts.get("shifts_computed", 0), json.dumps(detail, default=str),
             run_id)))


def build_store_from_env(env=None) -> Optional[PgAggregateStore]:
    """The MFGAI aggregate store, or None when no writable MFGAI connection is configured."""
    env = os.environ if env is None else env
    dsn = (env.get("MFGAI_APP_DSN") or "").strip()
    if not dsn or (env.get("MFGAI_AGGREGATES") or "on").strip().casefold() in {"off", "0", "false", "no"}:
        return None
    raw_timeout = (env.get("MFGAI_APP_STATEMENT_TIMEOUT_MS") or "30000").strip()
    if not raw_timeout.isdigit() or not 100 <= int(raw_timeout) <= 600000:
        raise SourceInvalidConfiguration("MFGAI_APP_STATEMENT_TIMEOUT_MS must be a whole number between 100 and 600000.")
    timeout = int(raw_timeout)
    kwargs = connection_policy.connect_kwargs(env, "MFGAI_APP")
    connection_policy.check_transport(dsn, env, "MFGAI_APP")

    def connect():
        conn = None
        try:
            import psycopg2
            conn = psycopg2.connect(dsn, **kwargs)
            conn.set_session(readonly=False, autocommit=False)
            with conn.cursor() as cur:
                # mfgai_app lives inside the factory database; refuse any other database.
                cur.execute("SELECT current_database()")
                identity = cur.fetchone()
                if not identity or str(identity[0]).casefold() != "factory":
                    raise SourceInvalidConfiguration("MFGAI_APP_DSN must target the factory database (schema mfgai_app).")
                connection_policy.check_role(cur, dsn, env, "MFGAI_APP")
                cur.execute("SET statement_timeout = %s", (timeout,))
            conn.commit()
            return conn
        except Exception as exc:
            if conn is not None:
                conn.close()
            raise classify(exc) from None                            # sanitised; the DSN never reaches the caller
    return PgAggregateStore(connect)


def _definition_hash() -> str:
    sql = (Path(__file__).with_name("daily_view_query.sql")).read_text(encoding="utf-8")
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()[:12]


class AggregatedRepository:
    """Wraps PostgresRepository; every method not defined here is the wrapped repository's."""

    def __init__(self, inner, store, *, on_demand_days: int = ON_DEMAND_DAYS):
        self._inner = inner
        self._store = store
        self._on_demand_days = on_demand_days
        self._latest: Dict[str, tuple] = {}
        self._defn = _definition_hash()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    # -- eligibility --------------------------------------------------------------------------------
    @staticmethod
    def _eligible(m) -> bool:
        return m.history_type == 1 and m.time_calculation_type == 1

    def _bundle_key(self, m) -> str:
        s = self._inner.settings
        return f"v{BUNDLE_VERSION}:{self._defn}:maxdiff={int(s.max_diff_part_count)}:cut={int(m.cut_max)}"

    def _last_closed_day(self, machine_id: str) -> Optional[date]:
        """Days strictly before the newest recorded day are complete and immutable."""
        cached = self._latest.get(machine_id)
        if cached and time.time() - cached[1] < 600:
            newest = cached[0]
        else:
            newest = self._inner.latest_history_timestamp(machine_id)
            self._latest[machine_id] = (newest, time.time())
        return None if newest is None else newest.date() - timedelta(days=1)

    # -- short-lived memo (one question asks several metrics over the same window) ---------------------------
    _MEMO_TTL = 120.0          # coverage checks of a window (raw history days with rows)
    _LIVE_MEMO_TTL = 15.0      # the open (current) day: at most 15 s old, so live data stays live

    _MEMO_MAX = 8192           # entries; a 37-machine year request needs a few hundred

    def _memo(self, key, compute, ttl: Optional[float] = None):
        memo = self.__dict__.setdefault("_memo_store", {})
        hit = memo.get(key)
        now = time.time()
        if ttl is None:
            ttl = self._LIVE_MEMO_TTL if key and key[0] == "live" else self._MEMO_TTL
        if hit is not None and len(hit) > 2:
            ttl = hit[2]                       # entries stored by prefetch carry their own lifetime
        if hit is not None and now - hit[0] <= ttl:
            return hit[1]
        value = compute()
        memo[key] = (now, value) if ttl in (self._MEMO_TTL, self._LIVE_MEMO_TTL) else (now, value, ttl)
        if len(memo) > self._MEMO_MAX:
            for k in sorted(memo, key=lambda k: memo[k][0])[:self._MEMO_MAX // 2]:
                memo.pop(k, None)
        return value

    def _window_ttl(self, w: TimeWindow) -> float:
        """Memo lifetime of a coverage answer: anything reaching into the last day can still gain rows (a day of
        margin covers a MFGAI host clock that differs from the database clock; no extra query)."""
        return self._MEMO_TTL if w.end <= datetime.now() - timedelta(days=1) else self._LIVE_MEMO_TTL

    # -- coverage checks (asked once per machine and metric by common.prepare; memoized like the bundles) -------
    # Whether a finished day's daily view exists is kept per DAY for an hour: every question window, shift and
    # metric shares it (a complete-dataset production question asked it once per shift, 5,076 catalog queries,
    # 40-50 s; 2026-11-20). A view that appears later only changes the coverage note, never a number: a day without
    # a view is read from the same FactoryDB SELECT run on raw history. Days of the last two days stay live (15 s).
    _VIEW_DAY_TTL = 3600.0

    def existing_views(self, machine_id, days):
        days = list(dict.fromkeys(days))
        if not days:
            return []
        cache = self.__dict__.setdefault("_view_days", {})
        now = time.time()
        recent_from = (datetime.now() - timedelta(days=2)).date()
        known, todo = {}, []
        for d in days:
            hit = cache.get((machine_id, d))
            ttl = self._LIVE_MEMO_TTL if d >= recent_from else self._VIEW_DAY_TTL
            if hit is not None and now - hit[0] <= ttl:
                known[d] = hit[1]
            else:
                todo.append(d)
        if todo:
            # Days that end before the machine's first record have no history, so no daily view (FactoryDB and
            # create_all_daily_views.sql only make views for days with rows): answered without the catalog query.
            # A complete-dataset question looked up 1,413 names for each of 37 machines, 34 of them recorded
            # since 2026-06-25 (2-17 s per lookup, two statement timeouts; 2026-11-23).
            try:
                last_empty = self._last_empty_day(machine_id)
                before = [d for d in todo if last_empty is not None and d <= last_empty]
            except Exception:
                before = []                                  # first record unknown: look every day up, as before
            if before:
                skip = set(before)
                for d in before:
                    cache[(machine_id, d)] = (now, False)
                    known[d] = False
                todo = [d for d in todo if d not in skip]
        if todo:
            present = set(self._inner.existing_views(machine_id, todo))      # one catalog query for all of them
            for d in todo:
                cache[(machine_id, d)] = (now, d in present)
                known[d] = d in present
            if len(cache) > 200000:
                cache.clear()
        return [d for d in days if known.get(d)]

    def history_rows_exist(self, machine_id, w):
        return self._memo(("rows_exist", machine_id, w.start, w.end),
                          lambda: self._inner.history_rows_exist(machine_id, w), ttl=self._window_ttl(w))

    def history_days_with_rows(self, machine_id, w):
        """Same answer as the repository's; memoized because OEE, downtime, setup and production each ask it for the
        same window (37 machines x 4 metrics took minutes in a fleet comparison, 2026-11-05 run 3)."""
        def compute():
            # Days before the machine's first record cannot have rows: probe only from that day on (a machine
            # recorded since today otherwise probed ~1,400 empty days, ~2 s each in a 37-machine comparison).
            first = self._first_record(machine_id)
            if first is not None and first > w.start:
                if first > w.end:
                    return []
                return self._days_with_rows(machine_id, TimeWindow(max(w.start, first), w.end))
            return self._days_with_rows(machine_id, w)
        return self._memo(("days_with_rows", machine_id, w.start, w.end), compute, ttl=self._window_ttl(w))

    def prefetch_days_with_rows(self, machine_id: str, windows: Sequence[TimeWindow]) -> int:
        """Answer history_days_with_rows for many short windows (e.g. every shift of a month) in ONE statement and
        keep the answers in the memo, so the per-window calls read them. Only windows that would be probed in
        FactoryDB as a whole (fewer than 3 stored full days) are batched; the rest keep their own path. Same answers:
        the same first-record trimming and the same per-day probe bounds."""
        if not hasattr(self._inner, "history_days_with_rows_many"):
            return 0
        try:
            m = self.get_machine(machine_id)
        except Exception:
            return 0
        memo = self.__dict__.setdefault("_memo_store", {})
        first = self._first_record(machine_id)
        todo, probe = [], []
        for w in dict.fromkeys(windows):
            key = ("days_with_rows", machine_id, w.start, w.end)
            if key in memo:
                continue
            if m is not None and self._eligible(m) and len(self._split_days(m, w)[0]) >= 3:
                continue
            if first is not None and first > w.start:
                if first > w.end:
                    memo[key] = (time.time(), [], self._window_ttl(w))
                    continue
                pw = TimeWindow(max(w.start, first), w.end)
            else:
                pw = w
            todo.append((key, w))
            probe.append(pw)
        if not probe:
            return 0
        got = self._inner.history_days_with_rows_many(machine_id, probe)
        now = time.time()
        for (key, w), days in zip(todo, got):
            memo[key] = (now, list(days), self._window_ttl(w))
        return len(todo)

    def _days_with_rows(self, machine_id: str, w: TimeWindow) -> List[date]:
        """history_days_with_rows, answering stored closed full days from their stored source row count.

        The repository probes day d over [d, d + 1 day] (inclusive) when the window covers the whole day - exactly
        the range of the day's stored fingerprint (row count, newest timestamp). Those counts are re-validated the
        same way as the stored bundles (stale_days: re-counted for windows up to verify_days_limit() days, and
        days stored empty always), so only edge days, the open day and days not stored are probed in FactoryDB.
        Measured 2026-11-12: 12 months x 37 machines spent ~9 s (summed) in 365 probes per machine."""
        try:
            m = self.get_machine(machine_id)
        except Exception:
            m = None
        if m is None or not self._eligible(m):
            return self._inner.history_days_with_rows(machine_id, w)
        full = self._split_days(m, w)[0]
        if len(full) < 3:
            return self._inner.history_days_with_rows(machine_id, w)
        key = self._bundle_key(m)
        try:
            # one fingerprint query for every check of w (whole days and edge halves), not one now and one later
            self.warm_fingerprints(m, w)
            stored = self._memo(("stored_fps", machine_id, key), lambda: self._store.fingerprints(machine_id, key))
            known = {d: stored[d][0] for d in full if d in stored and stored[d][0] is not None}
            for d in self.stale_days(machine_id, key, list(known)):
                known.pop(d, None)
        except Exception:
            return self._inner.history_days_with_rows(machine_id, w)
        out = {d for d, n in known.items() if n > 0}
        probe = [d for d in w.days() if d not in known]
        runs: List[List[date]] = []
        for d in probe:                                       # contiguous runs, one probe statement each
            if runs and d - runs[-1][-1] == timedelta(days=1):
                runs[-1].append(d)
            else:
                runs.append([d])
        for run in runs:
            lo = max(w.start, datetime.combine(run[0], datetime.min.time()))
            hi = min(w.end, datetime.combine(run[-1] + timedelta(days=1), datetime.min.time()))
            if hi <= lo:
                # the window's end midnight alone (probed as the point [d, d]): start one second earlier - the
                # day before is filtered out below, day d keeps exactly the same bounds
                lo = hi - timedelta(seconds=1)
            # same per-day bounds as the whole-window probe; days outside the run are not taken from this probe
            out |= {d for d in self._inner.history_days_with_rows(machine_id, TimeWindow(lo, hi)) if d in run}
        return sorted(out)

    def get_machine(self, machine_id: str):
        """Machine configuration, memoized for the settings refresh interval (30 s): one plant-level question
        read it ~3 times per machine, one after another (111 statements for 37 machines)."""
        return self._memo(("machine", machine_id), lambda: self._inner.get_machine(machine_id), ttl=30.0)

    def server_now(self):
        """The database clock (U-20) without a round trip per call: the offset between the database clock and this
        host's clock is measured at most every 30 s and applied to the host clock, so the value still advances
        (1,149 clock queries in one fleet daily trend)."""
        def offset():
            before = datetime.now()
            db = self._inner.server_now()
            return db - (before + (datetime.now() - before) / 2)
        return datetime.now() + self._memo(("db_clock_offset",), offset, ttl=30.0)

    def downtime_settings(self):
        """FactoryDB's downtime codes, memoized for the settings refresh interval (30 s): read once per window by
        every OEE/downtime calculation (1,088 reads in one fleet daily trend)."""
        return list(self._memo(("downtime_settings",), lambda: self._inner.downtime_settings(), ttl=30.0))

    def rejection_total(self, machine_id, w):
        """Same answer as the repository's; answered from one batched statement when _batch_checks ran for w."""
        return self._memo(("rejection_total", machine_id, w.start, w.end),
                          lambda: self._inner.rejection_total(machine_id, w), ttl=self._window_ttl(w))

    def direct_history_downtime(self, m, w):
        """FactoryDB's raw-count downtime path, scanning only from the machine's first record (exact: no rows exist
        before it). A machine recorded since today previously scanned 3.8 years in 90-day slices."""
        first = self._first_record(m.machine_id)
        if first is not None and first > w.start:
            if first > w.end:
                return {"status_seconds_by_status": {}, "downtime_seconds_by_code": {}}
            w = TimeWindow(first.replace(microsecond=0), w.end)
        return self._memo(("direct_downtime", m.machine_id, w.start, w.end),
                          lambda: self._inner.direct_history_downtime(m, w))

    def _first_record(self, machine_id: str) -> Optional[datetime]:
        """The machine's oldest history timestamp (cached 10 min); None when it has no history."""
        cached = self._first.get(machine_id) if hasattr(self, "_first") else None
        if cached and time.time() - cached[1] < 600:
            return cached[0]
        if not hasattr(self, "_first"):
            self._first = {}
        try:
            bounds = self._inner.machine_history_bounds(machine_id)
            first = bounds.get("min") if bounds.get("status") == "OK" else None
        except AttributeError:
            first = None
        self._first[machine_id] = (first, time.time())
        return first

    def _before_history(self, machine_id: str, d: date) -> bool:
        """View day d reads [d, d + 1 day]; it holds no rows when that ends before the first record.

        Such days are known-empty (nothing to compute or store): a machine configured or first recorded in
        2026 must not make a 2023-2026 window "not aggregated" (2026-11-05 bank run: S06/A07/O14)."""
        last = self._last_empty_day(machine_id)
        return last is not None and d <= last

    def _last_empty_day(self, machine_id: str) -> Optional[date]:
        """The last view day that ends before the machine's first record (days up to it are known-empty), or None.

        Same rule as ``datetime.combine(d + 1 day) < first``, worked out once per machine: loops over every day of
        a complete-dataset window called the per-day test 545,000 times (1 s of a 18 s plant question, 1 Dec 2026)."""
        first = self._first_record(machine_id)
        if first is None:
            return None
        last = first.date() - timedelta(days=1)
        if datetime.combine(last + timedelta(days=1), datetime.min.time()) >= first:
            last -= timedelta(days=1)                 # first record exactly at midnight: that day's view is not empty
        return last

    # -- bundles ------------------------------------------------------------------------------------
    def ensure_bundles(self, m, days: Sequence[date], *, allow_compute_days: Optional[int] = None) -> Dict[date, List[list]]:
        """Full-day aggregates for closed days (stored; missing ones computed in chunks and stored)."""
        key = self._bundle_key(m)
        days = list(days)
        # Stored closed days are re-validated against FactoryDB (row count + newest timestamp) at most once per memo
        # lifetime; a day whose raw history changed since it was stored (late or back-filled rows) is recomputed.
        cached = self._memo(("bundles", m.machine_id, key, tuple(days)), lambda: self._fresh_bundles(m, days, key))
        have = cached                                 # the memo entry itself: days computed below are added to it
        missing = [d for d in days if d not in have]
        limit = self._on_demand_days if allow_compute_days is None else allow_compute_days
        if len(missing) > limit:
            raise SourceRangeNeedsDailyViews(
                f"{len(missing)} historical day(s) of this machine are not aggregated in mfgai_app yet, and "
                f"recomputing them from raw history now would take about {len(missing) * 0.6 / 60:.0f} minute(s). "
                "The fleet aggregation job (scripts/aggregate_fleet.py) has not covered this period; choose a "
                "shorter custom date range or ask the administrator to run it.")
        for i in range(0, len(missing), CHUNK_DAYS):
            have.update(self.compute_days(m, missing[i:i + CHUNK_DAYS], key))
        return have

    def _fresh_bundles(self, m, days: Sequence[date], key: str) -> Dict[date, List[list]]:
        got = dict(self._store.get_bundles(m.machine_id, days, key))
        for d in self.stale_days(m.machine_id, key, list(got)):
            got.pop(d, None)
        return got

    def stale_days(self, machine_id: str, key: str, days: Sequence[date], long_window: bool = False) -> set:
        """Stored days whose FactoryDB raw history changed since aggregation (late or back-filled rows).

        Windows of up to ``verify_days_limit()`` stored days are fully re-fingerprinted (one index-only count per
        day); longer windows re-check only days stored with zero source rows - the cheap case that catches data
        filled into dates that were empty. Everything else is left to the scheduled aggregation job.
        """
        days = sorted(set(days))
        if not days:
            return set()

        def compute():
            known, stored = self._days_to_verify(machine_id, key, days, long_window=long_window)
            if not known:
                return set()
            current = self._current_fingerprints(machine_id, known)
            return {d for d in known if d in current and tuple(stored[d]) != tuple(current[d])}
        return self._memo(("stale", machine_id, key, tuple(days), long_window), compute)

    def _days_to_verify(self, machine_id: str, key: str, days: Sequence[date], long_window: bool = False):
        """(stored days of ``days`` whose raw history is re-fingerprinted now, their stored fingerprints).
        ``long_window``: ``days`` is one part of a longer request (e.g. a week of shifts of a complete-dataset
        question) - the long-window rule applies to it as to the whole request."""
        try:
            stored = self._memo(("stored_fps", machine_id, key), lambda: self._store.fingerprints(machine_id, key))
        except Exception:
            return [], {}
        known = [d for d in days if d in stored and stored[d][0] is not None]
        if long_window or len(known) > verify_days_limit():
            known = [d for d in known if stored[d][0] == 0]
        return known, stored

    def _current_fingerprints(self, machine_id: str, days: Sequence[date]) -> Dict[date, tuple]:
        """FactoryDB's current (row count, newest timestamp) per day, cached per day for the memo lifetime, so whole
        days and half days of one window - and every metric of one request - share a single raw-history query."""
        cache = self.__dict__.setdefault("_fp_cache", {})
        now = time.time()
        out, todo = {}, []
        for d in days:
            hit = cache.get((machine_id, d))
            if hit is not None and now - hit[0] <= self._MEMO_TTL:
                if hit[1] is not None:
                    out[d] = hit[1]
            else:
                todo.append(d)
        # A day whose [d, d + 1 day] range ends before the machine's first record has no rows: its fingerprint is
        # (0, None) without a count over raw history (a complete-dataset comparison re-counted ~1,000 such empty
        # days per machine on every question: 145 s; 2026-11-20). If older rows are ever inserted, the first record
        # moves back with them and these days are counted again.
        if todo and self._first_record(machine_id) is not None:
            last_empty = self._last_empty_day(machine_id)
            empty = [d for d in todo if last_empty is not None and d <= last_empty]
            for d in empty:
                cache[(machine_id, d)] = (now, (0, None))
                out[d] = (0, None)
            if empty:
                skip = set(empty)
                todo = [d for d in todo if d not in skip]
        for i in range(0, len(todo), 400):
            part = todo[i:i + 400]
            got = self._inner.day_fingerprints(machine_id, part)
            for d in part:
                cache[(machine_id, d)] = (now, got.get(d))
                if got.get(d) is not None:
                    out[d] = got[d]
        if len(cache) > 50000:
            cache.clear()
        return out

    def _batch_checks(self, m, windows: Sequence[TimeWindow]) -> None:
        """Answer the per-window checks of many windows of ONE machine in a few statements and keep them in the
        memo under the keys the per-window methods use (same answers):
        daily-view presence (one catalog query for all days), raw-history existence (history_rows_exist_many),
        days with rows (prefetch_days_with_rows) and late-data fingerprints (one count query for all days).
        Measured 2026-11-12: a 37-machine daily trend over a month asked ~5 statements per machine-day."""
        mid = m.machine_id
        memo = self.__dict__.setdefault("_memo_store", {})
        windows = list(dict.fromkeys(windows))
        now = time.time()
        all_days = sorted({d for w in windows for d in w.days()})
        self.existing_views(mid, all_days)          # fills the per-day view cache in one query (unknown days only)
        todo =[w for w in windows if ("rows_exist", mid, w.start, w.end) not in memo]
        if todo:
            for w, e in zip(todo, self._inner.history_rows_exist_many(mid, todo)):
                memo[("rows_exist", mid, w.start, w.end)] = (now, bool(e), self._window_ttl(w))
        self.prefetch_days_with_rows(mid, windows)
        if hasattr(self._inner, "rejection_total_many"):
            todo = [w for w in windows if ("rejection_total", mid, w.start, w.end) not in memo]
            if todo:
                for w, v in zip(todo, self._inner.rejection_total_many(mid, todo)):
                    memo[("rejection_total", mid, w.start, w.end)] = (now, v, self._window_ttl(w))
        if self._eligible(m):
            need = set()
            for w in windows:
                need |= self._fingerprint_needs(m, w)
            if need:
                self._current_fingerprints(mid, sorted(need))

    def _fingerprint_needs(self, m, w: TimeWindow) -> set:
        """Stored days whose current fingerprint the freshness checks of w will ask for."""
        full, halves, _ = self._split_days(m, w)
        need = set(self._days_to_verify(m.machine_id, self._bundle_key(m), full)[0]) if full else set()
        last_closed = self._last_closed_day(m.machine_id) if halves else None
        for d, (half, cut) in halves.items():
            if last_closed is None or d > last_closed:
                continue                                # open day: checked by its own range (_open_am_bundle)
            need |= set(self._days_to_verify(m.machine_id, self._half_key(m, half, cut), [d])[0])
        return need

    def warm_fingerprints(self, m, w: TimeWindow) -> None:
        """Fetch, in ONE query, the current fingerprints every freshness check of w will ask for (whole days and
        both edge halves); the checks then read them from the per-day cache."""
        if not self._eligible(m):
            return
        full, halves, _ = self._split_days(m, w)
        need = set(self._days_to_verify(m.machine_id, self._bundle_key(m), full)[0]) if full else set()
        last_closed = self._last_closed_day(m.machine_id) if halves else None
        for d, (half, cut) in halves.items():
            if last_closed is None or d > last_closed:
                continue                                # open day: checked by its own range (_open_am_bundle)
            need |= set(self._days_to_verify(m.machine_id, self._half_key(m, half, cut), [d])[0])
        if need:
            self._current_fingerprints(m.machine_id, sorted(need))

    def compute_days(self, m, days: Sequence[date], key: Optional[str] = None) -> Dict[date, List[list]]:
        """Compute closed full days from FactoryDB (read-only) and store them with their source fingerprint."""
        key = key or self._bundle_key(m)
        fps = self._inner.day_fingerprints(m.machine_id, days)
        computed = self._inner.view_day_bundles(m, days, datetime.combine(min(days), datetime.min.time()),
                                                datetime.combine(max(days) + timedelta(days=1), datetime.min.time()))
        self._store.put_bundles(m.machine_id, computed, key, fingerprints=fps)
        self._stored(m.machine_id, key, fps)
        return computed

    def _stored(self, machine_id: str, key: str, fps: Dict[date, tuple]) -> None:
        """Keep the memoized stored fingerprints and the per-day current ones in step with what was just stored."""
        self.__dict__.get("_memo_store", {}).pop(("stored_fps", machine_id, key), None)
        cache, now = self.__dict__.setdefault("_fp_cache", {}), time.time()
        for d, fp in (fps or {}).items():
            cache[(machine_id, d)] = (now, fp)

    def covers(self, m, w: TimeWindow) -> bool:
        """True when every closed full day of w is stored or within the on-demand budget."""
        if not self._eligible(m):
            return False
        last_closed = self._last_closed_day(m.machine_id)
        last_empty = self._last_empty_day(m.machine_id)
        full = [d for d in w.days() if last_closed is not None and d <= last_closed
                and w.start <= datetime.combine(d, datetime.min.time())
                and w.end >= datetime.combine(d + timedelta(days=1), datetime.min.time())
                and not (last_empty is not None and d <= last_empty)]
        try:
            have = self._store.get_bundles(m.machine_id, full, self._bundle_key(m))
        except Exception:
            return False
        return len(full) - len(have) <= self._on_demand_days

    def _split_days(self, m, w: TimeWindow):
        """(full, halves, live) view days of w.

        full   - closed days the window covers completely (stored whole-day bundles);
        halves - {day: (half, cut)} closed edge days the window starts or ends inside, e.g. a plant day starting
                 07:00: the first day is read from 07:00 ('pm') and the last day up to 07:00 ('am'). These are the
                 same rows the live statement reads for that day (its other bound lies outside the view day), so
                 they are stored and reused like whole days;
        live   - everything else (open days, a window starting and ending inside one day), evaluated live.
        """
        last_closed = self._last_closed_day(m.machine_id)
        full, halves, live = [], {}, []
        one_day = timedelta(days=1)
        last_empty = self._last_empty_day(m.machine_id)
        for d in w.days():
            if last_empty is not None and d <= last_empty:
                continue                                  # known-empty: before the machine's first record
            d0 = datetime.combine(d, datetime.min.time())
            closed = last_closed is not None and d <= last_closed
            if closed and w.start <= d0 and w.end >= d0 + one_day:
                full.append(d)
            elif closed and d0 < w.start < d0 + one_day and w.end >= d0 + one_day and not w.start.microsecond:
                halves[d] = ("pm", w.start.time())
            elif closed and d0 < w.end < d0 + one_day and w.start <= d0 and not w.end.microsecond:
                halves[d] = ("am", w.end.time())
            elif (last_closed is not None and d == last_closed + one_day and d0 < w.end < d0 + one_day
                  and w.start <= d0 and not w.end.microsecond):
                # the open (current) day read up to a time of day, e.g. a period ending at today's plant day start:
                # its rows become final during the day, so ensure_halves reuses them (_open_am_bundle)
                halves[d] = ("am", w.end.time())
            else:
                live.append(d)
        return full, halves, live

    def _half_key(self, m, half: str, cut) -> str:
        return f"{self._bundle_key(m)}:{half}@{cut.strftime('%H%M%S')}"

    def ensure_halves(self, m, halves: Dict[date, tuple]) -> Dict[date, List[list]]:
        """Half-day bundles of closed edge days: stored ones reused (re-validated like whole days), missing ones
        computed - both halves of each day in one statement - and stored."""
        out: Dict[date, List[list]] = {}
        by_cut: Dict[Any, Dict[str, List[date]]] = {}
        last_closed = self._last_closed_day(m.machine_id) if halves else None
        for d, (half, cut) in halves.items():
            if last_closed is None or d > last_closed:
                out[d] = self._open_am_bundle(m, d, cut)          # only 'am' halves of the open day get here
                continue
            by_cut.setdefault(cut, {}).setdefault(half, []).append(d)
        for cut, sides in by_cut.items():
            missing = set()
            for half, days in sides.items():
                key = self._half_key(m, half, cut)
                have = self._memo(("halves", m.machine_id, key, tuple(sorted(days))),
                                  lambda days=days, key=key: self._fresh_bundles(m, days, key))
                out.update({d: have[d] for d in days if d in have})
                missing |= {d for d in days if d not in have}
            if missing:
                computed = {}
                ordered = sorted(missing)
                for i in range(0, len(ordered), CHUNK_DAYS):
                    computed.update(self.compute_halves(m, ordered[i:i + CHUNK_DAYS], cut))
                for half, days in sides.items():
                    for d in days:
                        if d in missing:
                            out[d] = computed.get((d, half), [])
                            memo_key = ("halves", m.machine_id, self._half_key(m, half, cut), tuple(sorted(days)))
                            hit = self.__dict__.get("_memo_store", {}).get(memo_key)
                            if hit is not None:
                                hit[1][d] = out[d]           # later metrics of this request reuse it
        return out

    def _open_key(self, m, cut) -> str:
        return self._half_key(m, "am", cut) + ":open"

    def _open_am_bundle(self, m, d: date, cut) -> List[list]:
        """Rows of the open day d with starttime <= d + cut (what the live path evaluates for a window ending there).

        Once a sample after cut's 15-minute bucket exists, those rows are final (open_half_fingerprint): they are
        stored in mfgai_app under the ':open' half key with that fingerprint and reused while it is unchanged; late
        rows change the fingerprint and the bundle is recomputed. Before that, the bundle is evaluated live and not
        stored. Re-checked at most every _LIVE_MEMO_TTL seconds, as the live path is re-evaluated."""
        key = self._open_key(m, cut)
        d0 = datetime.combine(d, datetime.min.time())

        def compute():
            fp = self._inner.open_half_fingerprint(m.machine_id, d, cut)
            if fp is not None:
                try:
                    stored = self._store.fingerprints(m.machine_id, key).get(d)
                    if stored is not None and tuple(stored) == tuple(fp):
                        got = self._store.get_bundles(m.machine_id, [d], key).get(d)
                        if got is not None:
                            return got
                except Exception:
                    pass                                        # store unavailable: evaluate as before
            bundle = self._inner.view_day_bundles(m, [d], d0, datetime.combine(d, cut)).get(d, [])
            if fp is not None:
                try:
                    self._store.put_bundles(m.machine_id, {d: bundle}, key, fingerprints={d: fp})
                except Exception:
                    pass                                        # not stored: the next request evaluates it again
            return bundle
        return self._memo(("open_am", m.machine_id, d, cut, key), compute, ttl=self._LIVE_MEMO_TTL)

    def store_open_halves(self, m, cut) -> str:
        """Hourly job: store the open day's rows up to cut once they are final (see _open_am_bundle).
        Returns a short status for the job log."""
        if not self._eligible(m):
            return "skipped"
        last_closed = self._last_closed_day(m.machine_id)
        if last_closed is None:
            return "no history"
        d = last_closed + timedelta(days=1)
        if self._inner.open_half_fingerprint(m.machine_id, d, cut) is None:
            return f"{d} up to {cut.strftime('%H:%M')} not final yet"
        self._open_am_bundle(m, d, cut)
        return f"{d} up to {cut.strftime('%H:%M')} stored"

    def compute_halves(self, m, days: Sequence[date], cut) -> Dict[tuple, List[list]]:
        """Both half-day bundles (split at ``cut``) of closed days from FactoryDB (read-only), stored with the day's
        source fingerprint - the same late-data check as whole days."""
        fps = self._inner.day_fingerprints(m.machine_id, days)
        lo = datetime.combine(min(days), datetime.min.time())
        hi = datetime.combine(max(days) + timedelta(days=1), datetime.min.time())
        computed = self._inner.view_day_bundles(m, days, lo, hi, cut=cut)
        for half in ("am", "pm"):
            key = self._half_key(m, half, cut)
            self._store.put_bundles(m.machine_id, {d: computed.get((d, half), []) for d in days}, key,
                                    fingerprints=fps)
            self._stored(m.machine_id, key, fps)
        return computed

    def _window_bundles(self, m, w: TimeWindow) -> List[List[list]]:
        """Bundles for every view day _union_days reads for w, in day order."""
        full, halves, live = self._split_days(m, w)
        out = dict(self.ensure_bundles(m, full)) if full else {}       # copy: never mutate the memo entry
        if halves:
            out.update(self.ensure_halves(m, halves))
        if live:
            # the open (current) day is recomputed at most every _MEMO_TTL seconds, not once per metric
            out.update(self._memo(("live", m.machine_id, tuple(live), w.start, w.end, self._bundle_key(m)),
                                  lambda: self._inner.view_day_bundles(m, live, w.start, w.end)))
        return [out.get(d, []) for d in sorted(out)]

    def _live_days(self, m, w: TimeWindow) -> List[date]:
        """The view days of ``w`` that _window_bundles evaluates live (same rule as there)."""
        return self._split_days(m, w)[2]

    def prefetch_windows(self, pairs: Sequence[tuple], workers: Optional[int] = None) -> int:
        """Evaluate the live view days of many (machine_id, window) pairs concurrently and keep them in the memo.

        Each pair is EXACTLY the window a later calculation asks for, so the later call reads the memo instead of
        running the statement itself; results are identical (same ``view_day_bundles`` statement, same bounds).
        Workers use short-lived read-only connections from the repository's own connection factory (same DSN and
        session policy) and close them afterwards. ``MFGAI_PARALLEL_QUERIES`` (default 4; <= 1 disables) sets the
        concurrency. Any failure only skips the prefetch: the normal sequential path then runs as before.

        Measured 2026-11-06 (remote FactoryDB DB): these statements are 70-80 % of shift-wise and multi-machine
        ranking time, ~0.5-2 s each when run one after another on the single shared connection."""
        from concurrent.futures import ThreadPoolExecutor
        connect = getattr(self._inner, "_connect", None)
        if workers is None:
            raw = os.environ.get("MFGAI_PARALLEL_QUERIES", "").strip()
            workers = int(raw) if raw.isdigit() else 4
        if connect is None or workers <= 1:
            return 0
        memo = self.__dict__.setdefault("_memo_store", {})
        jobs, seen = [], set()
        for mid, w in pairs:
            m = self.get_machine(mid)
            if m is None or not self._eligible(m):
                continue
            live = self._live_days(m, w)
            key = ("live", mid, tuple(live), w.start, w.end, self._bundle_key(m))
            if not live or key in seen:
                continue
            hit = memo.get(key)
            if hit is not None and time.time() - hit[0] <= (hit[2] if len(hit) > 2 else self._LIVE_MEMO_TTL):
                continue
            seen.add(key)
            jobs.append((m, live, w, key))
        if len(jobs) < 2:
            return 0
        settings, inner_cls = self._inner.settings, type(self._inner)
        tz = getattr(self._inner, "plant_timezone", None)

        # Units of work: per machine, the days of all its windows; each view day is evaluated ONCE and its rows
        # are split into every window of that day (view_day_bundles segments) - e.g. a month of shifts read each
        # day 2-3 times, once per shift window touching it (measured 2026-11-12: 60 statements for 32 days).
        # A machine's days are split into chunks so a single-machine request still uses every worker.
        by_machine: Dict[str, List[tuple]] = {}
        for j in jobs:
            by_machine.setdefault(j[0].machine_id, []).append(j)
        from .postgres_repository import max_inline_view_days
        per_machine = max(1, -(-workers // len(by_machine)))
        units = []
        for mjobs in by_machine.values():
            days = sorted({d for _, live, _, _ in mjobs for d in live})
            size = min(max_inline_view_days(), max(1, -(-len(days) // per_machine)))
            for i in range(0, len(days), size):
                part = set(days[i:i + size])
                segs = [(d, f"{n}|{d.isoformat()}", w.start, w.end)
                        for n, (_, live, w, _) in enumerate(mjobs) for d in live if d in part]
                units.append((mjobs[0][0], segs))

        def run(batch):
            out = []
            try:
                repo = inner_cls(connect(), settings, connect=None, plant_timezone=tz, settings_refresh_seconds=1e9)
            except Exception:
                return out
            try:
                for m, segs in batch:
                    out.append((m.machine_id, repo.view_day_bundles(m, [], None, None, segments=segs)))
            except Exception:
                _log.warning("Building stored day bundles failed for a machine batch; those days are computed on demand", exc_info=True)
            finally:
                try:
                    repo._conn.close()
                except Exception:
                    _log.debug("Closing a database connection failed", exc_info=True)
            return out

        try:
            db_now = self._inner.server_now()
        except Exception:
            db_now = None
        n = min(workers, len(units))
        got: Dict[str, Dict[str, List[list]]] = {}
        with ThreadPoolExecutor(max_workers=n) as pool:
            for result in pool.map(run, [units[i::n] for i in range(n)]):
                for mid, by_key in result:
                    got.setdefault(mid, {}).update(by_key)
        results = []
        for mid, mjobs in by_machine.items():
            parts = got.get(mid, {})
            for n_, (_, live, w, key) in enumerate(mjobs):
                keys = [f"{n_}|{d.isoformat()}" for d in live]
                if all(k in parts for k in keys):          # a failed chunk leaves its windows to the normal path
                    results.append((key, {d: parts[k] for d, k in zip(live, keys)}))
        stored = 0
        windows = {key: w for _, _, w, key in jobs}
        for key, value in results:
            # closed windows: long enough for the whole request; windows still open: one minute, so live
            # data is never older than that for a later request with the same window
            closed = db_now is not None and windows[key].end <= db_now
            memo[key] = (time.time(), value, self._MEMO_TTL if closed else 60.0)
            stored += 1
        return stored

    def prefetch_checks(self, pairs: Sequence[tuple], workers: Optional[int] = None) -> int:
        """Run every per-machine check a plant-level calculation of these (machine_id, window) pairs will make -
        view existence, history existence and coverage, late-data fingerprints, and the stored/half/live bundles - for
        all machines concurrently, then hand the results to this repository's memo, so the unchanged sequential
        calculation reads them instead of querying FactoryDB machine after machine (measured 2026-11-12: a 37-machine
        month spent ~45 s in these checks one after another).

        Each worker uses its own short-lived FactoryDB connection (same factory, DSN and session policy as
        prefetch_windows) and this repository's mfgai_app store. ``MFGAI_PARALLEL_QUERIES`` (default 4; <= 1
        disables) sets the concurrency. Any failure only skips that part of the prefetch: the normal sequential
        path then runs as before."""
        from concurrent.futures import ThreadPoolExecutor
        connect = getattr(self._inner, "_connect", None)
        if workers is None:
            raw = os.environ.get("MFGAI_PARALLEL_QUERIES", "").strip()
            workers = int(raw) if raw.isdigit() else 4
        if connect is None or workers <= 1:
            return 0
        jobs, seen = [], set()
        for mid, w in pairs:
            if (mid, w.start, w.end) in seen:
                continue
            seen.add((mid, w.start, w.end))
            try:
                m = self.get_machine(mid)
            except Exception:
                continue
            if m is not None:
                jobs.append((m, w))
        if len(jobs) < 2:
            return 0
        memo = self.__dict__.setdefault("_memo_store", {})
        fp_cache = self.__dict__.setdefault("_fp_cache", {})
        first = self.__dict__.setdefault("_first", {})
        views = self.__dict__.setdefault("_view_days", {})
        seed = (dict(memo), dict(fp_cache), dict(self._latest), dict(first), dict(views))
        settings, inner_cls = self._inner.settings, type(self._inner)
        tz = getattr(self._inner, "plant_timezone", None)

        def run(batch):
            try:
                inner = inner_cls(connect(), settings, connect=None, plant_timezone=tz, settings_refresh_seconds=1e9)
            except Exception:
                return None
            w_repo = AggregatedRepository(inner, self._store, on_demand_days=self._on_demand_days)
            w_repo._memo_store, w_repo._fp_cache = dict(seed[0]), dict(seed[1])
            w_repo._latest, w_repo._first, w_repo._view_days = dict(seed[2]), dict(seed[3]), dict(seed[4])
            try:
                by_m: Dict[str, list] = {}
                for m, w in batch:
                    by_m.setdefault(m.machine_id, [m, []])[1].append(w)
                for m, ws in by_m.values():
                    if len(ws) > 1:
                        try:
                            w_repo._batch_checks(m, ws)
                        except Exception:
                            pass                          # each window then asks its own checks below
                for m, w in batch:
                    steps = [lambda: w_repo.existing_views(m.machine_id, w.days()),
                             lambda: w_repo.history_rows_exist(m.machine_id, w),
                             lambda: w_repo.history_days_with_rows(m.machine_id, w)]
                    if self._eligible(m):
                        steps += [lambda: w_repo.warm_fingerprints(m, w), lambda: w_repo._window_bundles(m, w)]
                    for step in steps:
                        try:
                            step()
                        except Exception:
                            pass                          # the sequential path will ask (and report) it itself
            finally:
                try:
                    inner._conn.close()
                except Exception:
                    _log.debug("Closing a database connection failed", exc_info=True)
            return w_repo._memo_store, w_repo._fp_cache, w_repo._latest, w_repo._first, w_repo._view_days

        # all windows of a machine go to the same worker, so _batch_checks can answer them in a few statements
        groups: Dict[str, list] = {}
        for m, w in jobs:
            groups.setdefault(m.machine_id, []).append((m, w))
        group_list = list(groups.values())
        n = min(workers, len(group_list))
        if n < 2 and len(jobs) >= 2:
            n = min(workers, len(jobs))
            batches = [jobs[i::n] for i in range(n)]
        else:
            batches = [[j for g in group_list[i::n] for j in g] for i in range(n)]
        merged = 0
        with ThreadPoolExecutor(max_workers=n) as pool:
            for result in pool.map(run, batches):
                if result is None:
                    continue
                # newest entry wins; the timestamp is entry[0] in the memo/fingerprint caches, entry[1] in the
                # (value, fetched_at) machine caches
                for target, source, ts in zip((memo, fp_cache, self._latest, first, views), result, (0, 0, 1, 1, 0)):
                    for k, v in source.items():
                        cur = target.get(k)
                        if cur is None or v[ts] > cur[ts]:
                            target[k] = v
                            merged += 1
        return merged

    @staticmethod
    def _sum(bundles, kind, key=None) -> Optional[Decimal]:
        total, seen = Decimal(0), False
        for rows in bundles:
            for r in rows:
                if r[0] == kind and (key is None or r[1] == key) and r[6] is not None:
                    total += Decimal(r[6])
                    seen = True
        return total if seen else None

    @staticmethod
    def _by_key(bundles, kind) -> Dict[Any, Decimal]:
        out: Dict[Any, Decimal] = {}
        for rows in bundles:
            for r in rows:
                if r[0] == kind:
                    out[r[1]] = out.get(r[1], Decimal(0)) + Decimal(r[6] or 0)
        return out

    # -- view-based methods (same results as PostgresRepository) ------------------------------------
    def status_seconds(self, m, w, status_code):
        if not self._eligible(m):
            return self._inner.status_seconds(m, w, status_code)
        cnt = self._by_key(self._window_bundles(m, w), "status").get(status_code, 0)
        return int(cnt) * int(self._inner.settings.frequency_seconds)

    def status_seconds_by_status(self, m, w):
        if not self._eligible(m):
            return self._inner.status_seconds_by_status(m, w)
        f = int(self._inner.settings.frequency_seconds)
        return {str(k): int(v) * f for k, v in self._by_key(self._window_bundles(m, w), "status").items()}

    def downtime_seconds_by_code(self, m, w):
        if not self._eligible(m):
            return self._inner.downtime_seconds_by_code(m, w)
        f = int(self._inner.settings.frequency_seconds)
        return {str(k): int(v) * f for k, v in self._by_key(self._window_bundles(m, w), "code12").items()}

    def downtime_seconds_for_code(self, m, w, code, history_type=1):
        if history_type != 1 or not self._eligible(m):
            return self._inner.downtime_seconds_for_code(m, w, code, history_type=history_type)
        cnt = self._by_key(self._window_bundles(m, w), "code12").get(code, 0)
        return int(cnt) * int(self._inner.settings.frequency_seconds)

    def time_and_part_count(self, m, w):
        if not self._eligible(m):
            return self._inner.time_and_part_count(m, w)
        b = self._window_bundles(m, w)
        if not (self._sum(b, "rows") or 0):
            return None                                   # the whole-window GROUP BY returns no row
        f = int(self._inner.settings.frequency_seconds)
        statuses = self._by_key(b, "status")
        has_running = "11" in statuses                    # sum(tct) FILTER (status='11') is NULL otherwise
        return TimePartCount(m.machine_id, float((self._sum(b, "tpt") or 0) * f),
                             float(self._sum(b, "tct") or 0) if has_running else None,
                             float(statuses.get("11", 0) * f), float(self._sum(b, "tpcty") or 0))

    def counter_diagnostics(self, m, w):
        if not self._eligible(m):
            return self._inner.counter_diagnostics(m, w)
        b = self._window_bundles(m, w)
        cnt = sum(self._by_key(b, "status").values(), Decimal(0))
        g = lambda k: int(self._sum(b, k) or 0)
        return CounterDiagnostics(g("rows"), g("d_ok"), g("d_neg"), g("d_big"), g("d_null"),
                                  int(cnt) * int(self._inner.settings.frequency_seconds), ())

    def sop_rows(self, m, w):
        if not self._eligible(m):
            return self._inner.sop_rows(m, w)
        acc: Dict[tuple, Decimal] = {}
        for rows in self._window_bundles(m, w):
            for r in rows:
                if r[0] == "sop":
                    acc[tuple(r[1:6])] = acc.get(tuple(r[1:6]), Decimal(0)) + Decimal(r[6] or 0)
        return [SopRow(str(k[0]), str(k[1]), str(k[2]), str(k[3]), float(v), float(k[4]))
                for k, v in acc.items()]

    def setup_episode_count(self, m, w):
        if not self._eligible(m):
            return self._inner.setup_episode_count(m, w)
        total, prev_last = 0, None
        for rows in self._window_bundles(m, w):
            if not rows or not any(r[0] == "rows" and r[6] for r in rows):
                continue                                  # an empty view day does not break an island
            first = next((r for r in rows if r[0] == "first"), None)
            last = next((r for r in rows if r[0] == "last"), None)
            total += int(self._sum([rows], "setup_isl") or 0)
            is_setup = lambda r: r is not None and r[1] == "12" and r[2] == "2"
            if is_setup(prev_last) and is_setup(first):
                total -= 1                                # the island continues across midnight
            prev_last = last
        return total

    def alarm_code_counts(self, m, w) -> Dict[str, Dict[str, Any]]:
        """Type-1 alarm records per code (FactoryDB GetAlarmCount unit) with first/last record time."""
        out: Dict[str, Dict[str, Any]] = {}
        for rows in self._window_bundles(m, w):
            for r in rows:
                if r[0] == "alarm":
                    d = out.setdefault(str(r[1]), {"count": 0, "first": r[7], "last": r[8]})
                    d["count"] += int(r[6])
                    d["first"], d["last"] = min(d["first"], r[7]), max(d["last"], r[8])
        return out

    # -- production screen --------------------------------------------------------------------------
    def _shift_key(self) -> str:
        return f"s{SHIFT_VERSION}:{self._defn}:freq={int(self._inner.settings.frequency_seconds)}"

    def _open_shift_key(self, m, w: TimeWindow) -> Optional[str]:
        """Store key of a FINISHED shift that ends on the open (current) day, or None while it can still change.

        A shift's production-screen rows are built only from daily-view rows with starttime <= its end (plus
        earlier look-back days, which are closed days checked by _drop_stale_shifts). On the open day those rows
        are final once a sample after the end's 15-minute bucket exists (open_half_fingerprint, the same rule as
        _BOUNDED_DAY_END_SQL); late rows change that fingerprint. The fingerprint is part of the key, so a late
        row simply misses the stored entry and the shift is recomputed (no row is updated or deleted).
        Measured 2026-11-12: the last plant day's 15:30-24:00 and 00:00-07:00 shifts were recomputed live for every
        machine on every production question (~1.4 s per machine)."""
        last_closed = self._last_closed_day(m.machine_id)
        if last_closed is None or not hasattr(self._inner, "open_half_fingerprint"):
            return None
        open_day = last_closed + timedelta(days=1)
        if w.end.date() != open_day:
            return None
        cut = w.end.time()
        fp = self._memo(("open_fp", m.machine_id, open_day, cut),
                        lambda: self._inner.open_half_fingerprint(m.machine_id, open_day, cut),
                        ttl=self._LIVE_MEMO_TTL)
        if fp is None:
            return None
        return f"{self._shift_key()}:open:{fp[0]}:{fp[1].isoformat()}"

    def production_screen_rows_batch(self, m, shifts, known_views=None, request_days=None):
        """``request_days``: days of the whole question this batch belongs to; over verify_days_limit() days the
        stored shifts are re-checked like stored days of a long window (empty ones only - the scheduled job
        re-verifies the rest). A complete-dataset production question re-counted every stored day a week at a time
        (372 queries, 69-145 s; 2026-11-20)."""
        last_closed = self._last_closed_day(m.machine_id)
        key = self._shift_key()
        closed = [last_closed is not None and s["window"].end.date() <= last_closed for s in shifts]
        keys: List[Optional[str]] = []
        for s, c in zip(shifts, closed):
            if c:
                keys.append(key)
            else:
                try:
                    keys.append(self._open_shift_key(m, s["window"]))
                except Exception:
                    keys.append(None)                   # not stored: computed live as before
        stored: Dict[tuple, tuple] = {}                 # each window has exactly one key
        for k in {k for k in keys if k is not None}:
            stored.update(self._store.get_shifts(
                m.machine_id, [s["window"] for s, sk in zip(shifts, keys) if sk == k], k))
        stored = self._drop_stale_shifts(m, stored,
                                         long_window=bool(request_days and request_days > verify_days_limit()))
        out: List[Optional[list]] = [None] * len(shifts)
        todo = []
        for i, s in enumerate(shifts):
            hit = stored.get((s["window"].start, s["window"].end)) if keys[i] is not None else None
            if hit is not None:
                out[i] = hit[0]
            else:
                todo.append(i)
        if todo:
            rows = self._inner.production_screen_rows_batch(m, [shifts[i] for i in todo], known_views=known_views)
            exists = self._inner.history_rows_exist_many(m.machine_id, [shifts[i]["window"] for i in todo])
            for i, r in zip(todo, rows):
                out[i] = r
            by_key: Dict[str, list] = {}
            for i, r, e in zip(todo, rows, exists):
                if keys[i] is not None:
                    by_key.setdefault(keys[i], []).append((shifts[i]["window"], r, e))
            for k, items in by_key.items():
                try:
                    self._store.put_shifts(m.machine_id, items, k)
                except Exception:
                    if k == key:
                        raise                           # closed shifts: unchanged behaviour
        return out

    def _recheck_empty_shifts(self, machine_id: str, stored: Dict[tuple, tuple]) -> Dict[tuple, tuple]:
        """Drop stored shifts recorded as 'no history' whose window has raw history now (back-filled data)."""
        empty = [k for k, v in stored.items() if not v[1]]
        if not empty:
            return stored
        windows = [TimeWindow(s, e) for s, e in empty]
        now_exist = self._memo(("empty_shifts", machine_id, tuple(empty)),
                               lambda: list(self._inner.history_rows_exist_many(machine_id, windows)))
        refreshed = {k for k, e in zip(empty, now_exist) if e}
        return {k: v for k, v in stored.items() if k not in refreshed} if refreshed else stored

    def _drop_stale_shifts(self, m, stored: Dict[tuple, tuple], long_window: bool = False) -> Dict[tuple, tuple]:
        """Stored shifts are reused only while their raw history is unchanged.

        A shift on day s reads FactoryDB rows of days s-COUNTER_LOOKBACK_DAYS .. s+1, so it is recomputed when any of
        those days changed since aggregation, or when it was stored without history and history exists now.
        """
        if not stored:
            return stored
        stored = self._recheck_empty_shifts(m.machine_id, stored)
        last_closed = self._last_closed_day(m.machine_id)
        if not stored or last_closed is None:
            return stored
        shift_days = sorted({s.date() for s, _ in stored})
        lo, hi = shift_days[0] - timedelta(days=COUNTER_LOOKBACK_DAYS), min(shift_days[-1] + timedelta(days=1), last_closed)
        span = [lo + timedelta(days=n) for n in range((hi - lo).days + 1)]
        stale = self.stale_days(m.machine_id, self._bundle_key(m), span, long_window=long_window)
        if not stale:
            return stored
        return {k: v for k, v in stored.items()
                if not any(k[0].date() - timedelta(days=COUNTER_LOOKBACK_DAYS) <= d <= k[0].date() + timedelta(days=1)
                           for d in stale)}

    def _shift_flags(self, machine_id, windows, key):
        """Stored shifts' presence and history flag without their interval rows (get_shifts when the store has no
        lighter query)."""
        flags = getattr(self._store, "get_shift_flags", None)
        return flags(machine_id, windows, key) if flags else self._store.get_shifts(machine_id, windows, key)

    def history_rows_exist_many(self, machine_id, windows):
        key, last_closed = self._shift_key(), self._last_closed_day(machine_id)
        closed = [last_closed is not None and w.end.date() <= last_closed for w in windows]
        stored = self._shift_flags(machine_id, [w for w, c in zip(windows, closed) if c], key)
        stored = self._recheck_empty_shifts(machine_id, stored)
        res, todo = [None] * len(windows), []
        for i, w in enumerate(windows):
            hit = stored.get((w.start, w.end)) if closed[i] else None
            if hit is not None:
                res[i] = hit[1]
            else:
                todo.append(i)
        if todo:
            for i, e in zip(todo, self._inner.history_rows_exist_many(machine_id, [windows[i] for i in todo])):
                res[i] = e
        return res

    def uncached_shift_days(self, m, day_windows) -> int:
        """Calendar days whose shifts would still be computed from raw history (one store query)."""
        last_closed, key = self._last_closed_day(m.machine_id), self._shift_key()
        windows = [sh.window() for _, ws in day_windows for sh in ws]
        stored = self._shift_flags(m.machine_id, windows, key) if last_closed is not None else {}
        n = 0
        for day, ws in day_windows:
            if not all(sh.end.date() <= last_closed and (sh.start, sh.end) in stored for sh in ws)                     if last_closed is not None else True:
                n += 1
        return n
