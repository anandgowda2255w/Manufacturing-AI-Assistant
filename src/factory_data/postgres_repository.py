"""PostgreSQL implementation of :class:`factory_data.repository.FactoryRepository`.

Every query is a parameterised port of a verified FactoryDB query (FactoryWebAPI
``DBConnection.cs``); the FactoryDB original is named in each method
docstring. Values are never concatenated into SQL. Only the daily-view identifiers
are composed, and those are validated by ``window.view_name`` and quoted with
``psycopg2.sql.Identifier``. Numeric site settings (frequency, MaxDiffPartCount,
per-machine maximums) are integers read from the FactoryDB database and are cast with
``int()`` before they are placed in SQL text.

Deliberate differences from FactoryDB:

* Queries return ``None`` / an empty list when nothing matches, instead of FactoryDB's
  ``ExecuteGetQueryfield(..., 0)`` which turns "no rows" into 0.
* A window can span any number of calendar days; FactoryDB supports two.
* Missing daily views are reported explicitly (``existing_views``).

The connection is treated as read-only: no statement here writes.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .dashboard_contract import DASHBOARD_COLUMNS, DASHBOARD_SQL, normalize_value
from .errors import SourceRangeNeedsDailyViews, SourceUnreachable, SourceSchemaMismatch, classify
from .machine_config import DEVICE_SETTINGS_SQL, MachineConfig
from .repository import (AlarmEpisode, AlarmEpisodes, AlarmSample, AlarmSetting, CounterDiagnostics, DowntimeSetting, SopRow,
                         TimePartCount)
import contextlib
from contextvars import ContextVar
import hashlib
import logging
import os
import re
import sys
import threading
import time

from . import audit
from .errors import FactoryDataSourceError
from .settings import FactorySettings, read_settings
from .window import TimeWindow, view_name

logger = logging.getLogger(__name__)
_SQL_PROFILE = ContextVar("mfgai_factory_data_sql_profile", default=None)


@contextlib.contextmanager
def query_profile(label: str):
    """Collect safe SQL counts/timings for one synchronous backend tool call."""
    stats = {"label": label, "calls": 0, "failed": 0, "operations": {},
             "connect_seconds": 0.0, "execute_seconds": 0.0, "fetch_seconds": 0.0}
    token = _SQL_PROFILE.set(stats)
    try:
        yield stats
    finally:
        _SQL_PROFILE.reset(token)
        operations = ",".join(f"{name}:{count}" for name, count in sorted(stats["operations"].items())) or "none"
        logger.info(
            "FactoryDB SQL profile tool=%s calls=%d failed=%d operations={%s} "
            "connection_ms=%.3f execute_ms=%.3f fetch_ms=%.3f",
            label, stats["calls"], stats["failed"], operations,
            stats["connect_seconds"] * 1000, stats["execute_seconds"] * 1000,
            stats["fetch_seconds"] * 1000,
        )


def _record_profile(operation, connect_seconds, execute_seconds, fetch_seconds, failed=False):
    stats = _SQL_PROFILE.get()
    if stats is None:
        return
    stats["calls"] += 1
    stats["failed"] += int(failed)
    stats["operations"][operation] = stats["operations"].get(operation, 0) + 1
    stats["connect_seconds"] += connect_seconds
    stats["execute_seconds"] += execute_seconds
    stats["fetch_seconds"] += fetch_seconds


# Source-exact SELECT emitted by the supplied FactoryDB
# FactoryAppLibrary/DBConnection.cs::CreateMachineView. The CREATE MATERIALIZED
# VIEW wrapper was removed and its three values remain bound parameters.
_DAILY_VIEW_SQL = Path(__file__).with_name("daily_view_query.sql").read_text(encoding="utf-8").strip()
if _DAILY_VIEW_SQL.count("%s") != 3:  # fail closed if the source template is edited incorrectly
    raise RuntimeError("FactoryDB daily-view query template has an invalid parameter contract")
_INLINE_DAILY_VIEW_SQL = _DAILY_VIEW_SQL.replace(
    "to_timestamp(%s::text, 'YYYYMMDDHH24MISS'::text)", "day_ref.day_start::timestamp", 1
).replace(
    "to_timestamp(%s::text, 'YYYYMMDDHH24MISS'::text)",
    "(day_ref.day_start::timestamp + interval '1 day')", 1
)
# Same SELECT with the view's upper source bound taken from day_ref.day_end (see _BOUNDED_DAY_REF_SQL).
_BOUNDED_INLINE_DAILY_VIEW_SQL = _DAILY_VIEW_SQL.replace(
    "to_timestamp(%s::text, 'YYYYMMDDHH24MISS'::text)", "day_ref.day_start::timestamp", 1
).replace(
    "to_timestamp(%s::text, 'YYYYMMDDHH24MISS'::text)", "day_ref.day_end", 1
)
# Upper source bound of view day d (day_list.d) when only rows with starttime <= day_list.hi are read
# (param: machine id).
# The view's window functions are LEAD (next row) and running-from-day-start ones (LAG, running max/sum), and
# its rows are 15-minute time_bucket groups whose starttime is the group's first sample. Every group with
# starttime <= hi lies in a bucket up to time_bucket(hi), so its samples and their LEAD rows all lie at or before
# the first sample at/after the end of that bucket: evaluating the day only up to that sample yields exactly the
# same rows with starttime <= hi as the full day. When hi reaches the day end, the full day is read as before.
# Measured 2026-11-12: a period ending at midnight made every machine evaluate the whole open day (~1 s each)
# for the samples stamped exactly 00:00:00.
_BOUNDED_DAY_END_SQL = (
    "CASE WHEN day_list.hi >= day_list.d::timestamp + interval '1 day' "
    "THEN day_list.d::timestamp + interval '1 day' "
    "ELSE coalesce((SELECT min(b.timestamp1) FROM machinerealtimehistory b WHERE b.machineid = %s::text "
    "AND b.timestamp1 >= time_bucket('00:15:00'::interval, greatest(day_list.hi, day_list.d::timestamp)) "
    "+ interval '15 minutes' AND b.timestamp1 <= day_list.d::timestamp + interval '1 day'), "
    "day_list.d::timestamp + interval '1 day') END"
)


# Measured on the FactoryDB history (HMC-2, 7 days): the inline CreateMachineView SELECT
# costs ~0.6 s per machine-day, so one statement can evaluate about
# statement_timeout / 0.6 s days before PostgreSQL cancels it.
INLINE_VIEW_SECONDS_PER_DAY = 0.6
# Raw-history count slices: counts are additive, so slicing is exact and keeps each
# statement well inside the timeout (full HMC-2 history in one scan took 37-51 s).
DIRECT_COUNT_SLICE_DAYS = 90


def max_inline_view_days() -> int:
    override = os.environ.get("MFGAI_MAX_INLINE_VIEW_DAYS", "").strip()
    if override.isdigit() and int(override) > 0:
        return int(override)
    try:
        timeout_ms = int(os.environ.get("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "") or 30000)
    except ValueError:
        timeout_ms = 30000
    return max(1, int(timeout_ms / 1000 / INLINE_VIEW_SECONDS_PER_DAY))


def _extra_connections() -> int:
    """Read-only connections a repository may open besides its own, for readers running in parallel."""
    try:
        return max(0, min(8, int(os.environ.get("MFGAI_FACTORY_EXTRA_CONNECTIONS", "3"))))
    except ValueError:
        return 3


class _SpareConnection:
    """One extra read-only connection, opened on first use (same connect function and session settings)."""

    def __init__(self, connect):
        self._connect = connect
        self._conn = None


class PostgresRepository:
    supports_source_daily_view_fallback = True
    # Preserve the deployed FactoryDB import column's actual spelling.
    ORDER_INPUT_COLS = ("picode", "sapproductionorder", "sapproductionorderquatity", "sapfinishmaterialcode",
                        "sapfinishmaterialdescription", "sapoperationsequenceno", "sapoperataiontext", "sapsetuptime",
                        "sapcycletime", "sapmachineno", "sapworkcenterno", "saporderstatus",
                        "assigned", "closed")
    ORDER_OUTPUT_COLS = ("pocode", "sctnewrework", "sctplandate", "sctworkcentercode", "sctstatus", "sctstartexecution",
                         "sctfinishexecution", "sctpartoutputproductionqty", "sctrejectionqty",
                         "sctrejectionreason", "sctsetuptime", "sctmachinetime", "sctoperatorid", "exported")

    def __init__(self, conn, settings: FactorySettings, connect=None, *, plant_timezone: Optional[str] = None,
                 settings_refresh_seconds: float = 30.0, clock=time.monotonic):
        """``connect`` (optional) builds a fresh read-only connection; one dropped connection is re-established
        automatically. ``plant_timezone`` (IANA name, from MFGAI_PLANT_TIMEZONE) is the reference zone of the
        timezone-naive manufacturing timestamps (U-17). FactoryDB settings are re-read at most every
        ``settings_refresh_seconds`` (0 = at every calculation) and each calculation uses ONE snapshot (U-14)."""
        settings.validate()
        self._conn = conn
        self._connect = connect
        self._cached = settings
        self._loaded_at = clock()
        self._refresh_s = float(settings_refresh_seconds)
        self._clock = clock
        self._tls = threading.local()
        self._refresh_lock = threading.Lock()
        # A repository instance owns one psycopg2 connection. psycopg2 allows
        # sharing a connection between threads, but cursors still participate
        # in the same transaction; serialize execute/fetch/rollback so one
        # request cannot roll back another request's in-flight read.
        self._query_lock = threading.RLock()
        self.plant_timezone = plant_timezone
        self.settings_error: Optional[str] = None      # set when the latest reload was rejected

    # -- settings snapshots (U-14) ---------------------------------------------------
    @property
    def settings(self) -> FactorySettings:
        snap = getattr(self._tls, "snapshot", None)
        return snap if snap is not None else self._cached

    @contextlib.contextmanager
    def snapshot(self):
        """All reads inside the block see the same settings. Changes made in FactoryDB while a calculation runs
        apply to the NEXT calculation."""
        if getattr(self._tls, "snapshot", None) is not None:          # nested: keep the outer snapshot
            yield self._tls.snapshot
            return
        self._refresh_settings_if_due()
        self._tls.snapshot = self._cached
        try:
            yield self._cached
        finally:
            self._tls.snapshot = None

    def _refresh_settings_if_due(self) -> None:
        if self._refresh_s > 0 and self._clock() - self._loaded_at < self._refresh_s:
            return
        with self._refresh_lock:
            if self._refresh_s > 0 and self._clock() - self._loaded_at < self._refresh_s:
                return
            old = self._cached
            try:
                new = read_settings(self._q, stale_after_seconds=old.stale_after_seconds,
                                    stale_multiplier=old.stale_multiplier)
            except FactoryDataSourceError as exc:
                # invalid or unreadable new values are REJECTED: keep the last valid snapshot and audit it
                self.settings_error = exc.public_message
                audit.record("config_change", "rejected", "factory-database (change made outside MFGAI)",
                             reason=exc.category, detail=exc.public_message)
                self._loaded_at = self._clock()
                return
            self.settings_error = None
            self._loaded_at = self._clock()
            for k, v in new.as_audit_dict().items():
                prev = getattr(old, k)
                if prev != v:
                    audit.record("config_change", "applied", "factory-database (change made outside MFGAI)",
                                 setting=k, previous_value=prev, new_value=v)
            self._cached = new

    # -- plumbing ----------------------------------------------------------
    def _q(self, sql_text, params: Sequence[Any] = ()) -> List[tuple]:
        operation = sys._getframe(1).f_code.co_name
        if self._query_lock.acquire(blocking=False):
            try:
                return self._execute_query(sql_text, params, operation)
            finally:
                self._query_lock.release()
        # the shared connection is busy with another reader (the parts of one question run at the same time,
        # llm/pipeline_log.py: run_all): use an extra connection rather than wait, up to MFGAI_FACTORY_EXTRA_CONNECTIONS
        spare = self._take_spare()
        if spare is None:
            with self._query_lock:
                return self._execute_query(sql_text, params, operation)
        try:
            return self._execute_query(sql_text, params, operation, holder=spare)
        finally:
            self._return_spare(spare)

    def _take_spare(self):
        """An idle extra connection holder, a new one while under the limit, or None (then the reader waits)."""
        if getattr(self, "_connect", None) is None:
            return None
        lock = self.__dict__.setdefault("_spare_lock", threading.Lock())
        with lock:
            idle = self.__dict__.setdefault("_spares_idle", [])
            if idle:
                return idle.pop()
            made = self.__dict__.get("_spares_made", 0)
            if made >= _extra_connections():
                return None
            self._spares_made = made + 1
        return _SpareConnection(self._connect)

    def _return_spare(self, spare) -> None:
        with self._spare_lock:
            if spare._conn is None or getattr(spare._conn, "closed", 0):
                self._spares_made -= 1          # dropped: a new one may be opened later
            else:
                self._spares_idle.append(spare)

    def _execute_query(self, sql_text, params: Sequence[Any], operation: str, holder=None) -> List[tuple]:
        """Run one read-only statement. Any driver error is replaced by a sanitised
        :class:`FactoryDataSourceError` (no host, user, database or password text). ``holder``: the object whose
        ``_conn`` / ``_connect`` are used (an extra connection for a parallel reader); this repository by default."""
        h = self if holder is None else holder
        last = None
        for attempt in (0, 1):
            connection_acquire_seconds = sql_execute_seconds = fetch_seconds = 0.0
            try:
                acquire_started = time.perf_counter()
                if h._conn is None or getattr(h._conn, "closed", 0):
                    if h._connect is None:
                        raise SourceUnreachable()
                    h._conn = h._connect()
                connection_acquire_seconds = time.perf_counter() - acquire_started
                rendered = self._render_diagnostic_sql(sql_text, h._conn)
                with h._conn.cursor() as cur:
                    execute_started = time.perf_counter()
                    cur.execute(sql_text, tuple(params))
                    sql_execute_seconds = time.perf_counter() - execute_started
                    fetch_started = time.perf_counter()
                    rows = cur.fetchall()
                    fetch_seconds = time.perf_counter() - fetch_started
                logger.debug(
                    "FactoryDB query timing: operation=%s query_id=%s attempt=%s "
                    "connection_acquire_ms=%.3f sql_execute_ms=%.3f fetch_ms=%.3f rows=%s",
                    operation, hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:16], attempt + 1,
                    connection_acquire_seconds * 1000, sql_execute_seconds * 1000,
                    fetch_seconds * 1000, len(rows),
                )
                _record_profile(operation, connection_acquire_seconds, sql_execute_seconds, fetch_seconds)
                if sql_execute_seconds >= 0.5:
                    logger.warning(
                        "Slow FactoryDB SELECT: operation=%s query_id=%s execute_ms=%.3f fetch_ms=%.3f rows=%s",
                        operation, hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:16],
                        sql_execute_seconds * 1000, fetch_seconds * 1000, len(rows),
                    )
                return rows
            except Exception as exc:
                _record_profile(operation, connection_acquire_seconds, sql_execute_seconds, fetch_seconds,
                                failed=True)
                last = classify(exc)
                # Keep production responses sanitized while retaining safe
                # query, parameter-type, and PostgreSQL diagnostics for operators.
                # Parameter values, DSNs, and quoted data literals are excluded.
                sqlstate = getattr(exc, "pgcode", None)
                if "rendered" not in locals():
                    rendered = self._render_diagnostic_sql(sql_text, h._conn)
                query_id = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:16]
                diag = getattr(exc, "diag", None)
                position = getattr(diag, "statement_position", None)
                pg_message = getattr(exc, "pgerror", None) or str(exc)
                pg_message = self._sanitize_diagnostic_text(pg_message)
                param_types = [type(value).__name__ for value in params]
                logger.warning(
                    "FactoryDB read failed: operation=%s query_id=%s sqlstate=%s driver_error=%s "
                    "position=%s attempt=%s category=%s parameter_types=%s pg_message=%s sql_template=%s",
                    operation, query_id, sqlstate or "unavailable", type(exc).__name__,
                    position or "unavailable", attempt + 1, last.category, param_types,
                    pg_message[:800], rendered[:1800],
                )
                try:
                    if h._conn is not None and not getattr(h._conn, "closed", 1):
                        h._conn.rollback()
                except Exception:
                    logger.debug("Rolling back the read-only transaction failed", exc_info=True)
                # one reconnect after a dropped connection; never for query/permission errors
                if attempt == 0 and isinstance(last, SourceUnreachable) and h._connect is not None:
                    h._conn = None
                    continue
                # Preserve the internal exception chain for protected debugging;
                # public callers still use describe_error() and expose only the
                # sanitized category/message.
                raise last from exc
            finally:
                try:
                    if h._conn is not None and not getattr(h._conn, "closed", 1):
                        h._conn.rollback()      # read-only: never leave a transaction open
                except Exception:
                    logger.debug("Rolling back the read-only transaction failed", exc_info=True)
        raise last                                  # pragma: no cover

    @classmethod
    def _render_diagnostic_sql(cls, sql_text, connection) -> str:
        try:
            renderer = getattr(sql_text, "as_string", None)
            rendered = renderer(connection) if renderer is not None else str(sql_text)
        except Exception:
            rendered = str(sql_text)
        return cls._sanitize_diagnostic_text(rendered)

    @staticmethod
    def _sanitize_diagnostic_text(value: Any) -> str:
        text = " ".join(str(value or "").split())
        text = re.sub(r"(?i)\b(password|passwd|token|secret|dsn)\s*=\s*[^\s;,]+",
                      r"\1=[redacted]", text)
        # Literal SQL values and PostgreSQL's quoted offending values are not
        # needed to diagnose syntax/schema errors and may contain user data.
        return re.sub(r"'(?:''|[^'])*'", "'[redacted]'", text)

    @staticmethod
    def _sec(dt: datetime) -> datetime:
        # FactoryDB formats timestamps as yyyyMMddHHmmss (whole seconds).
        return dt.replace(microsecond=0)

    def _inline_daily_relation(self, w: TimeWindow, machine_id: str, *, check_history: bool = True):
        """Return the source-backed per-day relation and its bound parameters.

        The source-backed path must not turn an empty history source into a valid
        zero through the aggregate's COALESCE expressions.
        """
        if check_history and not self.history_rows_exist(machine_id, w):
            raise LookupError("FactoryDB daily-view calculation has no historical source rows in this period")
        relation = (
            "(SELECT generated.* FROM "
            "generate_series(%s::date::timestamp, %s::date::timestamp, interval '1 day') "
            "AS day_ref(day_start) "
            "CROSS JOIN LATERAL (" + _INLINE_DAILY_VIEW_SQL + ") AS generated)"
        )
        return relation, [w.start.date(), w.end.date(), machine_id]

    def _union_days(self, machine_id: str, w: TimeWindow, columns: str, extra_where: str = "",
                    extra_params: Sequence[Any] = (), known_views: Optional[Sequence[date]] = None,
                    check_source_history: bool = True):
        """Use FactoryDB daily views when complete; otherwise run their exact
        source SELECT read-only over filtered history, once per requested day.

        FactoryDB's materialized-view definition is itself the business logic. Its
        inline use preserves the per-day window boundaries and 15-minute buckets
        without writing manufacturing objects or transferring raw rows to Python.
        """
        from psycopg2 import sql as psql
        parts, params = [], []
        days = w.days()
        if known_views is not None:
            present = [d for d in days if d in set(known_views)]
        else:
            try:
                present = self.existing_views(machine_id, days)
            except Exception:
                # View-catalog/search_path failure does not prevent a raw-history
                # read if the source table itself is readable and verified by prepare().
                present = []
        if len(present) != len(days):
            if len(days) > max_inline_view_days():
                # Fail fast with an accurate reason instead of waiting for a statement timeout.
                raise SourceRangeNeedsDailyViews()
            # Run the exact CreateMachineView SELECT in a LATERAL subquery for
            # each day. This retains its daily LEAD/LAG/reset semantics, including
            # FactoryDB's inclusive next-midnight sample. The date series keeps SQL
            # size constant for long ranges; each source scan remains date-bounded.
            relation_text, relation_params = self._inline_daily_relation(
                w, machine_id, check_history=check_source_history)
            relation = psql.SQL(relation_text)
            part = psql.SQL("SELECT {cols} FROM {rel} AS daily_rows "
                            "WHERE machineid = %s AND starttime BETWEEN %s AND %s").format(
                cols=psql.SQL(columns), rel=relation)
            if extra_where:
                part += psql.SQL(" AND " + extra_where)
            parts.append(part)
            params += relation_params + [machine_id, self._sec(w.start), self._sec(w.end)]
            params += list(extra_params)
            return psql.SQL(" UNION ALL ").join(parts), params
        for d in present:
            part = psql.SQL(
                "SELECT {cols} FROM {v} WHERE machineid = %s AND starttime BETWEEN %s AND %s"
                + (" AND " + extra_where if extra_where else "")
            ).format(cols=psql.SQL(columns), v=psql.Identifier(view_name(machine_id, d)))
            parts.append(part)
            params += [machine_id, self._sec(w.start), self._sec(w.end)]
            params += list(extra_params)
        return psql.SQL(" UNION ALL ").join(parts), params

    # -- machines / config -----------------------------------------------------
    @staticmethod
    def _machine_from_row(r) -> MachineConfig:
        return MachineConfig(
            machine_id=r[0], machine_name=r[1], group_id=r[2], brand_id=r[3],
            history_type=r[4], time_calculation_type=r[5], ignore_alarms=bool(r[6]),
            pwr_max=r[7], opr_max=r[8], cut_max=r[9], dt_classification_type=r[10] or 0,
            enabled=bool(r[11]) if r[11] is not None else True)

    def get_machine(self, machine_id: str) -> Optional[MachineConfig]:
        rows = self._q(DEVICE_SETTINGS_SQL + " WHERE machineid = %s", (machine_id,))
        return self._machine_from_row(rows[0]) if rows else None

    _REPORTABLE_FROM = ("FROM devicesettings ds, groupsettings gs, categorysettings cs, inchargesettings ic, "
                        "machinebrandsettings bs WHERE ds.groupid = gs.groupid AND ds.categoryid = cs.categoryid "
                        "AND ds.inchargeid = ic.inchargeid AND ds.brandid = bs.brandid AND ds.enable1 = true")

    def list_machines(self, include_disabled: bool = False) -> List[MachineConfig]:
        """The machines FactoryDB REPORTS ON: ``enable1 = true`` AND a row in groupsettings, categorysettings,
        inchargesettings and machinebrandsettings (U-19/U-22, verified in OEEController's machine selection,
        CommonController's machine pickers and DashboardController). ``include_disabled=True`` returns every
        devicesettings row (configuration lookup only)."""
        if include_disabled:
            return [self._machine_from_row(r) for r in self._q(DEVICE_SETTINGS_SQL + " ORDER BY machineid")]
        sql_text = ("SELECT ds.machineid, ds.machinename, ds.groupid, ds.brandid, ds.historytype, "
                    "ds.timecalculationtype, ds.ignorealarms, ds.pwrmax, ds.oprmax, ds.cutmax, ds.dtclasscalc, "
                    "ds.enable1 " + self._REPORTABLE_FROM + " ORDER BY ds.machineid")
        return [self._machine_from_row(r) for r in self._q(sql_text)]

    def excluded_enabled_machines(self) -> List[str]:
        """Enabled machines that FactoryDB's reports silently drop because a group/category/in-charge/brand record is
        missing. Reported as a warning so plant totals are never silently incomplete (U-22)."""
        rows = self._q("SELECT ds.machineid FROM devicesettings ds WHERE ds.enable1 = true AND ds.machineid NOT IN "
                       "(SELECT ds.machineid " + self._REPORTABLE_FROM + ") ORDER BY ds.machineid")
        return [r[0] for r in rows]

    # -- availability ----------------------------------------------------------
    def existing_views(self, machine_id: str, days: Sequence[date]) -> List[date]:
        """Days whose daily view resolves through this connection's search_path (one round trip).

        ``to_regclass`` is used so the answer matches what the report SQL (which references the view unqualified,
        exactly as FactoryDB does) can actually read. FactoryDB itself checks ``pg_matviews`` by name only
        (DBConnection.CheckforMaterializedViewExists); a view that exists in a schema outside the search path is
        therefore visible to FactoryDB's check but unreadable by the report SQL - ``view_locations`` reports that case.
        """
        days = list(days)
        if not days:
            return []
        names = [view_name(machine_id, d) for d in days]
        # The third column flags an EMPTY materialized view (no heap pages). A materialized view is a snapshot taken
        # when it was created/refreshed; one created before its day's history was inserted stays empty forever.
        rows = self._q("SELECT n, to_regclass(n) IS NOT NULL, "
                       "COALESCE((SELECT c.relkind = 'm' AND pg_relation_size(c.oid) = 0 FROM pg_class c "
                       "WHERE c.oid = to_regclass(n)), false) FROM unnest(%s::text[]) AS n", (names,))
        found = {r[0] for r in rows if r[1]}
        empty = {r[0] for r in rows if r[1] and len(r) > 2 and r[2]}
        present = [d for d, n in zip(days, names) if n in found]
        empty_days = [d for d, n in zip(days, names) if n in empty]
        if empty_days:
            # An empty view is stale when its day [d, d + 1 day] has raw history: compute that day inline instead.
            windows = [TimeWindow(datetime.combine(d, datetime.min.time()),
                                  datetime.combine(d + timedelta(days=1), datetime.min.time())) for d in empty_days]
            stale = {d for d, e in zip(empty_days, self.history_rows_exist_many(machine_id, windows)) if e}
            present = [d for d in present if d not in stale]
        return present

    def view_locations(self, machine_id: str, days: Sequence[date]) -> Dict[date, List[str]]:
        """Schemas holding a relation with each day's view name (any schema, any of view/matview/table).

        Used only to explain WHY ``existing_views`` found nothing: an entry here for a day that ``existing_views``
        did not return means the view exists but is not on the connection's search_path.
        """
        days = list(days)
        if not days:
            return {}
        names = {view_name(machine_id, d): d for d in days}
        rows = self._q(
            "SELECT c.relname, n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relname = ANY(%s) AND c.relkind IN ('m','v','r','p') "
            "AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg\\_toast%%' "
            "ORDER BY n.nspname", (list(names),))
        out: Dict[date, List[str]] = {}
        for relname, nspname in rows:
            out.setdefault(names[relname], []).append(nspname)
        return out

    def history_rows_exist(self, machine_id: str, w: TimeWindow) -> bool:
        rows = self._q("SELECT 1 FROM machinerealtimehistory WHERE machineid = %s "
                       "AND timestamp1 BETWEEN %s AND %s LIMIT 1",
                       (machine_id, self._sec(w.start), self._sec(w.end)))
        return bool(rows)

    def machine_history_rows_exist(self, m: MachineConfig, w: TimeWindow) -> bool:
        """Index-bounded source-existence check for the configured history type."""
        table = "machinerawdata" if m.history_type == 2 else "machinerealtimehistory"
        rows = self._q(f"SELECT 1 FROM {table} WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s LIMIT 1",
                       (m.machine_id, self._sec(w.start), self._sec(w.end)))
        return bool(rows)

    def counter_readings_exist(self, machine_id: str, w: TimeWindow, budget_seconds: Optional[float] = None):
        """True when at least one raw history row in the window has a numeric part-counter reading.

        Used only after a calculation returned zero parts, to tell a real zero from a machine whose counter
        never reported ('B'/'NA'/blank, e.g. while Offline). Stops at the first valid row.
        """
        # Checked in 31-day slices, newest first: one LIMIT 1 over years of rows WITHOUT a valid reading
        # scans every chunk of the machine and hit the statement timeout (VC-9, 2023-01-12..2026-09-30).
        # Returns True / False, or None when the time budget ran out before a valid reading was found
        # (callers then treat production as not established, never as zero).
        import time as _time
        from datetime import timedelta
        if budget_seconds is None:
            budget_seconds = float(os.environ.get("MFGAI_COUNTER_CHECK_BUDGET_S", "15"))
        deadline = _time.monotonic() + budget_seconds
        end = w.end
        while end > w.start:
            if _time.monotonic() > deadline:
                return None
            start = max(w.start, end - timedelta(days=31))
            rows = self._q("SELECT 1 FROM machinerealtimehistory WHERE machineid = %s AND timestamp1 BETWEEN %s AND %s "
                           "AND currentpartcounttotal IS NOT NULL AND currentpartcounttotal NOT IN ('B', 'NA', '') "
                           "LIMIT 1", (machine_id, self._sec(start), self._sec(end)))
            if rows:
                return True
            end = start
        return False

    def history_days_with_rows(self, machine_id: str, w: TimeWindow) -> List[date]:
        """Calendar dates with at least one raw record in the requested bounds.

        Probe each requested date using timestamp range predicates inside one SQL
        statement. Unlike ``timestamp1::date GROUP BY``, the correlated bounds
        remain index-eligible for a (machineid, timestamp1) index and PostgreSQL
        returns at most one row per requested date, not one row per source sample.
        This identifies unobserved dates without pulling history into Python.
        """
        rows = self._q(
            "SELECT day_ref.day_start::date "
            "FROM generate_series(%s::date::timestamp, %s::date::timestamp, interval '1 day') "
            "AS day_ref(day_start) "
            "WHERE EXISTS (SELECT 1 FROM machinerealtimehistory AS h "
            "WHERE h.machineid = %s "
            "AND h.timestamp1 >= GREATEST(day_ref.day_start, %s::timestamp) "
            "AND h.timestamp1 <= LEAST(day_ref.day_start + interval '1 day', %s::timestamp)) "
            "ORDER BY day_ref.day_start",
            (w.start.date(), w.end.date(), machine_id, self._sec(w.start), self._sec(w.end)))
        return [r[0] for r in rows]

    def history_days_with_rows_many(self, machine_id: str, windows: Sequence[TimeWindow]) -> List[List[date]]:
        """``history_days_with_rows`` for many windows in ONE statement (same per-day bounds); aligned with
        ``windows``. A month of shift windows asked one statement per window (88 for one machine-month)."""
        windows = list(windows)
        if not windows:
            return []
        rows = self._q(
            "SELECT w.ord, day_ref.day_start::date "
            "FROM unnest(%s::timestamp[], %s::timestamp[]) WITH ORDINALITY AS w(ws, we, ord) "
            "CROSS JOIN LATERAL generate_series(w.ws::date::timestamp, w.we::date::timestamp, interval '1 day') "
            "AS day_ref(day_start) "
            "WHERE EXISTS (SELECT 1 FROM machinerealtimehistory AS h WHERE h.machineid = %s "
            "AND h.timestamp1 >= GREATEST(day_ref.day_start, w.ws) "
            "AND h.timestamp1 <= LEAST(day_ref.day_start + interval '1 day', w.we)) "
            "ORDER BY w.ord, day_ref.day_start",
            ([self._sec(w.start) for w in windows], [self._sec(w.end) for w in windows], machine_id))
        out: List[List[date]] = [[] for _ in windows]
        for ord_, d in rows:
            out[int(ord_) - 1].append(d)
        return out

    def direct_history_downtime(self, m: MachineConfig, w: TimeWindow) -> Dict[str, Dict[str, int]]:
        """Exact FactoryDB raw-history downtime path for history type 1.

        FactoryDB's DBConnection.GetStatusTime and GetDowntimeDetails overloads
        count rows in machinerealtimehistory and multiply by the MQTT sampling
        frequency. This is the verified fallback when a daily materialized view
        is absent; it uses the same inclusive timestamp bounds and status/code
        filters. The aggregation stays in PostgreSQL, so Python receives only
        one row per status or downtime code.
        """
        if m.history_type != 1:
            raise ValueError("direct history downtime is only valid for history type 1")
        freq = int(self.settings.frequency_seconds)
        if freq < 1:
            raise ValueError("FactoryDB frequencyinseconds must be at least 1")
        # One scan grouped by (status, commondowntime) yields both FactoryDB aggregates:
        # count(status) per status, and count(commondowntime) per code for status '12'
        # (a NULL code keeps its zero-count group, as GROUP BY commondowntime does).
        # The former UNION ALL read the history heap twice (51 s for HMC-2's full history).
        # Long windows are read in non-overlapping slices [a, b) ... [y, end] so each
        # statement stays inside the timeout; the inclusive end bound is preserved.
        start, end = self._sec(w.start), self._sec(w.end)
        bounds, step = [start], timedelta(days=DIRECT_COUNT_SLICE_DAYS)
        while bounds[-1] + step < end:
            bounds.append(bounds[-1] + step)
        bounds.append(end)
        rows = []
        for a, b in zip(bounds, bounds[1:]):
            last = b == end
            rows += self._q(
                "SELECT status, commondowntime, count(*) AS samples, count(commondowntime) AS coded "
                "FROM machinerealtimehistory WHERE machineid=%s AND timestamp1 >= %s AND timestamp1 "
                + ("<=" if last else "<") + " %s "
                "AND status IS NOT NULL GROUP BY status, commondowntime",
                (m.machine_id, a, b))
        statuses, codes = {}, {}
        for status, code, samples, coded in rows:
            statuses[str(status)] = statuses.get(str(status), 0) + int(samples or 0) * freq
            if str(status) == "12":
                codes[str(code)] = codes.get(str(code), 0) + int(coded or 0) * freq
        return {"status_seconds_by_status": statuses, "downtime_seconds_by_code": codes}

    # -- time + part count -----------------------------------------------------
    def time_and_part_count(self, m: MachineConfig, w: TimeWindow) -> Optional[TimePartCount]:
        """Port of DBConnection.GetTimeAndPartCountDetailsMaterilizedView.

        ``time_calculation_type`` selects the power/cutting/operation-time rule as
        FactoryDB does: 2 = max-min of the cumulative counters per run of identical keys;
        1 = ``sum(cntstatus) * frequency`` (power time: status != 'B'; operation time:
        status = '11') and cutting-time deltas; 3 = sums of per-row counter deltas.

        VERIFIED SOURCE QUIRK (kept for parity, UNRESOLVED U-07): in type 3 FactoryDB
        bounds the cutting-time delta with ``oprmax`` and the operation-time delta with
        ``cutmax`` (apparently swapped).
        """
        from psycopg2 import sql as psql
        s = self.settings
        if m.history_type == 2:
            return self._time_and_part_count_raw(m, w)
        if m.history_type != 1:
            raise ValueError(f"unsupported history type {m.history_type}")
        t = m.time_calculation_type
        if t == 2:
            agg = ("COALESCE(max(NULLIF(NULLIF(powerontime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(powerontime,'B'),'NA')::numeric), NULL::numeric) AS tpt, "
                   "COALESCE(max(NULLIF(NULLIF(cuttingtime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(cuttingtime,'B'),'NA')::numeric), NULL::numeric) AS tct, "
                   "COALESCE(max(NULLIF(NULLIF(operationtime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(operationtime,'B'),'NA')::numeric), NULL::numeric) AS tot, ")
        elif t == 1:
            f = int(s.frequency_seconds)
            agg = (f"coalesce(sum(cntstatus) filter(where status!='B') * {f}, 0) AS tpt, "
                   f"coalesce(sum(cntstatus) filter(where status='11') * {f}, 0) AS tot, "
                   f"coalesce(sum(cuttingtime_diff) filter(where cuttingtime_diff>0 and "
                   f"cuttingtime_diff<={int(m.cut_max)}), 0) AS tct, ")
        elif t == 3:
            agg = (f"coalesce(sum(powerontime_diff) filter(where powerontime_diff>0 and "
                   f"powerontime_diff<={int(m.pwr_max)}), 0) AS tpt, "
                   f"coalesce(sum(cuttingtime_diff) filter(where cuttingtime_diff>0 and "
                   f"cuttingtime_diff<={int(m.opr_max)}), 0) AS tct, "
                   f"coalesce(sum(operationtime_diff) filter(where operationtime_diff>0 and "
                   f"operationtime_diff<={int(m.cut_max)}), 0) AS tot, ")
        else:
            raise ValueError(f"unsupported timecalculationtype {t}")

        cols = ("machineid, mainprogramname, productid, workorderid, stdcycletime, starttime, "
                "endtime, status, cntstatus, yieldcoefficient, powerontime, cuttingtime, "
                "operationtime, powerontime_diff, operationtime_diff, cuttingtime_diff, tpct, "
                "resetpowertime, resetcuttingtime, resetpartcount, resetoperation")
        union, params = self._union_days(m.machine_id, w, cols)
        extra_group = (", resetpowertime, resetcuttingtime, resetpartcount, resetoperation, "
                       "(seqnum - seqnum_d), (seqnum - seqnum_c), (seqnum - seqnum_o), "
                       "(seqnum - seqnum_p)") if t == 1 else ""
        maxdiff = int(s.max_diff_part_count)
        sql_text = psql.SQL(
            "SELECT machineid, sum(tpt) AS tpt, sum(tct) FILTER (WHERE status='11') AS tct, "
            "sum(tot) AS tot, sum(tpct) AS tpct FROM ("
            "SELECT machineid, status, mainprogramname, productid, workorderid, stdcycletime, "
            "min(starttime), max(endtime), " + agg +
            "coalesce(sum(tpct) filter(where tpct>=0 and tpct<" + str(maxdiff) + ") "
            "* yieldcoefficient, 0) AS tpct FROM ("
            "SELECT machineid, mainprogramname, productid, workorderid, stdcycletime, starttime, "
            "endtime, status, cntstatus, yieldcoefficient, powerontime, cuttingtime, operationtime, "
            "powerontime_diff, operationtime_diff, cuttingtime_diff, tpct, resetpowertime, "
            "resetcuttingtime, resetpartcount, resetoperation, "
            "row_number() over(partition by status order by starttime) AS seqnum_st, "
            "row_number() over(partition by resetpowertime order by starttime) AS seqnum_d, "
            "row_number() over(partition by resetcuttingtime order by starttime) AS seqnum_c, "
            "row_number() over(partition by resetoperation order by starttime) AS seqnum_o, "
            "row_number() over(partition by resetpartcount order by starttime) AS seqnum_p, "
            "row_number() over(order by starttime) AS seqnum FROM ("
        ) + union + psql.SQL(
            ") c) x GROUP BY machineid, status, mainprogramname, productid, workorderid, "
            "stdcycletime, yieldcoefficient, (seqnum - seqnum_st)" + extra_group +
            ") q GROUP BY machineid")
        rows = self._q(sql_text, params)
        if not rows:
            return None
        r = rows[0]
        f_ = lambda v: None if v is None else float(v)
        return TimePartCount(r[0], f_(r[1]), f_(r[2]), f_(r[3]), f_(r[4]))

    def _time_and_part_count_raw(self, m: MachineConfig, w: TimeWindow) -> Optional[TimePartCount]:
        """History type 2 branch (machinerawdata; counters are milliseconds)."""
        rows = self._q(
            "SELECT machineid, (max(powerontime::numeric)-min(powerontime::numeric))/1000, "
            "(max(cuttingtime::numeric)-min(cuttingtime::numeric))/1000, "
            "(max(operationtime::numeric)-min(operationtime::numeric))/1000, "
            "max(partcounttotal::numeric)-min(partcounttotal::numeric) "
            "FROM machinerawdata WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s "
            "AND powerontime NOT IN ('B','NA') AND cuttingtime NOT IN ('B','NA') "
            "AND operationtime NOT IN ('B','NA') AND partcounttotal NOT IN ('B','NA') "
            "GROUP BY machineid",
            (m.machine_id, self._sec(w.start), self._sec(w.end)))
        if not rows:
            return None
        r = rows[0]
        f_ = lambda v: None if v is None else float(v)
        return TimePartCount(r[0], f_(r[1]), f_(r[2]), f_(r[3]), f_(r[4]))

    # -- work order / part-wise / operator-wise ---------------------------------------
    _WO_SOURCE_COLS = ("machineid, mainprogramname, productid, workorderid, operatorid, stdcycletime, starttime, "
                       "processdeptn4, machinenamen5, processingstepn6, expectedqtyn8, n9, n10, endtime, status, "
                       "cntstatus, yieldcoefficient, powerontime, cuttingtime, operationtime, powerontime_diff, "
                       "operationtime_diff, cuttingtime_diff, tpct, resetpowertime, resetcuttingtime, "
                       "resetpartcount, resetoperation")

    def work_order_rows(self, m: MachineConfig, w: TimeWindow, kind: int) -> List[Dict[str, Any]]:
        """Port of DBConnection.GetWorkOrderQuery / GetWorkOderUtilization (history type 1 daily views).

        ``kind``: 1 = Work Order report (WorkOrderController -> Utility.GenerateWorkOrderDetails),
        2 = part-wise OEE (OeeUtilController OeeType 2), 3 = operator-wise OEE (OeeType 3).
        Runs of identical status/program/product/work order/std cycle time/yield (gap-and-island on
        ``seqnum - seqnum_d``) are summed exactly as FactoryDB does; kinds 2 and 3 drop program 'B'."""
        from psycopg2 import sql as psql
        if kind not in (1, 2, 3):
            raise ValueError(f"unsupported work-order query kind {kind}")
        if m.history_type != 1:
            raise ValueError("FactoryDB's work-order / part / operator queries read the daily views (history type 1) "
                             f"only; this machine has history type {m.history_type}")
        s, t = self.settings, m.time_calculation_type
        if t == 2:
            agg = ("COALESCE(max(NULLIF(NULLIF(powerontime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(powerontime,'B'),'NA')::numeric), NULL::numeric) AS tpt, "
                   "COALESCE(max(NULLIF(NULLIF(cuttingtime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(cuttingtime,'B'),'NA')::numeric), NULL::numeric) AS tct, "
                   "COALESCE(max(NULLIF(NULLIF(operationtime,'B'),'NA')::numeric) - "
                   "min(NULLIF(NULLIF(operationtime,'B'),'NA')::numeric), NULL::numeric) AS tot, ")
        elif t == 1:
            f = int(s.frequency_seconds)
            agg = (f"coalesce(sum(cntstatus) filter(where status!='B') * {f}, 0) AS tpt, "
                   f"coalesce(sum(cntstatus) filter(where status='11') * {f}, 0) AS tot, "
                   f"coalesce(sum(cuttingtime_diff) filter(where cuttingtime_diff>0 and "
                   f"cuttingtime_diff<={int(m.cut_max)}), 0) AS tct, ")
        elif t == 3:          # same (apparently swapped) bounds as FactoryDB, see time_and_part_count
            agg = (f"coalesce(sum(powerontime_diff) filter(where powerontime_diff>0 and "
                   f"powerontime_diff<={int(m.pwr_max)}), 0) AS tpt, "
                   f"coalesce(sum(cuttingtime_diff) filter(where cuttingtime_diff>0 and "
                   f"cuttingtime_diff<={int(m.opr_max)}), 0) AS tct, "
                   f"coalesce(sum(operationtime_diff) filter(where operationtime_diff>0 and "
                   f"operationtime_diff<={int(m.cut_max)}), 0) AS tot, ")
        else:
            raise ValueError(f"unsupported timecalculationtype {t}")
        maxdiff = int(s.max_diff_part_count)
        head = {
            1: ("SELECT machineid, productid, workorderid, stdcycletime, operatorid, processdeptn4, machinenamen5, "
                "processingstepn6, expectedqtyn8, n9, n10, min(mints) AS mints, max(maxts) AS maxts, "
                "sum(tpt) AS tpt, sum(tot) AS tot, sum(tpct) AS tpct, yieldcoefficient FROM ("),
            2: ("SELECT machineid, mainprogramname, productid, workorderid, stdcycletime, min(mints) AS mints, "
                "max(maxts) AS maxts, sum(tpt) AS tpt, sum(tot) AS tot, sum(tpct) AS tpct, yieldcoefficient FROM ("),
            3: ("SELECT machineid, mainprogramname, productid, workorderid, operatorid, stdcycletime, "
                "min(mints) AS mints, max(maxts) AS maxts, sum(tpt) AS tpt, sum(tot) AS tot, sum(tpct) AS tpct, "
                "yieldcoefficient FROM ("),
        }[kind]
        tail = {
            1: (") w GROUP BY machineid, productid, workorderid, operatorid, stdcycletime, processdeptn4, "
                "machinenamen5, processingstepn6, expectedqtyn8, n9, n10, yieldcoefficient ORDER BY machineid, mints"),
            2: (") w WHERE mainprogramname != 'B' GROUP BY machineid, mainprogramname, productid, workorderid, "
                "stdcycletime, yieldcoefficient ORDER BY machineid, mints"),
            3: (") w WHERE mainprogramname != 'B' GROUP BY machineid, mainprogramname, productid, workorderid, "
                "operatorid, stdcycletime, yieldcoefficient ORDER BY machineid, mints"),
        }[kind]
        union, params = self._union_days(m.machine_id, w, self._WO_SOURCE_COLS)
        extra_group = (", (seqnum - seqnum_p), (seqnum - seqnum_c), (seqnum - seqnum_o), (seqnum - seqnum_pt)"
                       if t == 1 else "")
        sql_text = psql.SQL(
            head +
            "SELECT machineid, status, mainprogramname, productid, workorderid, operatorid, stdcycletime, "
            "processdeptn4, machinenamen5, processingstepn6, expectedqtyn8, n9, n10, "
            "min(starttime) AS mints, max(endtime) AS maxts, " + agg +
            "coalesce(sum(tpct) filter(where tpct>=0 and tpct<" + str(maxdiff) + "), 0) AS tpct, yieldcoefficient "
            "FROM (SELECT " + self._WO_SOURCE_COLS + ", "
            "row_number() over(partition by status, mainprogramname, productid, workorderid, stdcycletime, "
            "yieldcoefficient order by starttime) AS seqnum_d, "
            "row_number() over(partition by resetpowertime order by starttime) AS seqnum_p, "
            "row_number() over(partition by resetcuttingtime order by starttime) AS seqnum_c, "
            "row_number() over(partition by resetoperation order by starttime) AS seqnum_o, "
            "row_number() over(partition by resetpartcount order by starttime) AS seqnum_pt, "
            "row_number() over(order by starttime) AS seqnum FROM (") + union + psql.SQL(
            ") x) y GROUP BY machineid, status, mainprogramname, productid, workorderid, operatorid, stdcycletime, "
            "processdeptn4, machinenamen5, processingstepn6, expectedqtyn8, n9, n10, yieldcoefficient, "
            "resetpowertime, resetcuttingtime, resetpartcount, resetoperation, (seqnum - seqnum_d)" + extra_group +
            tail)
        keys = {1: ("machine_id", "product_id", "work_order_id", "std_cycle_time", "operator_id", "n4", "n5", "n6",
                    "n8", "n9", "n10", "start", "end", "tpt", "tot", "tpct", "yield_coefficient"),
                2: ("machine_id", "program", "product_id", "work_order_id", "std_cycle_time", "start", "end", "tpt",
                    "tot", "tpct", "yield_coefficient"),
                3: ("machine_id", "program", "product_id", "work_order_id", "operator_id", "std_cycle_time", "start",
                    "end", "tpt", "tot", "tpct", "yield_coefficient")}[kind]
        return [dict(zip(keys, r)) for r in self._q(sql_text, params)]

    def work_order_downtime(self, m: MachineConfig, w: TimeWindow, product_id: str,
                            work_order_id: str) -> List[tuple]:
        """Port of DBConnection.GetWorkOrderMacroDetails: idle (status '12') seconds per downtime code for one
        product / work order inside ``w``, as (code, seconds) in query order."""
        from psycopg2 import sql as psql
        union, params = self._union_days(m.machine_id, w, "commondowntime, cntstatus",
                                         "status = '12' AND productid = %s AND workorderid = %s",
                                         extra_params=(product_id, work_order_id))
        sql_text = psql.SQL("SELECT commondowntime, sum(cntstatus) FROM (") + union + \
            psql.SQL(") x GROUP BY commondowntime")
        f = int(self.settings.frequency_seconds)
        return [(str(r[0]), int(r[1] or 0) * f) for r in self._q(sql_text, params)]

    def rejection_total_program(self, machine_id: str, program: str, w: TimeWindow) -> int:
        """Port of DBConnection.GetRejetedCountProgramWise (0 when no rows, as FactoryDB returns)."""
        rows = self._q("SELECT sum(rejectedcount) FROM rejectioncountdb WHERE mainprogramname=%s AND "
                       "timestamp1 BETWEEN %s AND %s AND machineid=%s GROUP BY machineid",
                       (program, self._sec(w.start), self._sec(w.end), machine_id))
        return int(rows[0][0]) if rows and rows[0][0] is not None else 0

    def sop_rows(self, m: MachineConfig, w: TimeWindow) -> List[SopRow]:
        """Port of DBConnection.GetSOPDetails (history type 1 views)."""
        from psycopg2 import sql as psql
        if m.history_type != 1:
            return []
        union, params = self._union_days(
            m.machine_id, w,
            "mainprogramname, productid, workorderid, stdcycletime, tpct, yieldcoefficient")
        maxdiff = int(self.settings.max_diff_part_count)
        sql_text = psql.SQL(
            "SELECT mainprogramname, productid, workorderid, stdcycletime, tpct, yieldcoefficient FROM ("
            "SELECT mainprogramname, productid, workorderid, stdcycletime, "
            "coalesce(sum(tpct) filter(where tpct>=0 and tpct<" + str(maxdiff) + "),0) AS tpct, "
            "yieldcoefficient FROM (") + union + psql.SQL(
            ") x GROUP BY mainprogramname, productid, workorderid, stdcycletime, yieldcoefficient"
            ") w GROUP BY mainprogramname, productid, workorderid, stdcycletime, tpct, yieldcoefficient")
        return [SopRow(str(r[0]), str(r[1]), str(r[2]), str(r[3]), float(r[4]), float(r[5]))
                for r in self._q(sql_text, params)]

    def counter_diagnostics(self, m: MachineConfig, w: TimeWindow) -> CounterDiagnostics:
        """Counts part-count intervals that FactoryDB's tpct filter drops.

        FactoryDB silently ignores intervals with tpct < 0 or tpct >= MaxDiffPartCount.
        MFGAI keeps that rule for the number but reports how many intervals were
        excluded so the exclusion is visible.
        """
        from psycopg2 import sql as psql
        if m.history_type != 1:
            return CounterDiagnostics(0, 0, 0, 0, 0, 0, ())
        union, params = self._union_days(m.machine_id, w, "tpct, cntstatus")
        maxdiff = int(self.settings.max_diff_part_count)
        sql_text = psql.SQL(
            "SELECT count(*), count(*) FILTER (WHERE tpct>=0 AND tpct<" + str(maxdiff) + "), "
            "count(*) FILTER (WHERE tpct<0), count(*) FILTER (WHERE tpct>=" + str(maxdiff) + "), "
            "count(*) FILTER (WHERE tpct IS NULL), coalesce(sum(cntstatus),0) FROM ("
        ) + union + psql.SQL(") u")
        r = self._q(sql_text, params)[0]
        return CounterDiagnostics(int(r[0]), int(r[1]), int(r[2]), int(r[3]), int(r[4]),
                                  int(r[5]) * int(self.settings.frequency_seconds), ())

    # -- status time / downtime ---------------------------------------------
    def status_seconds(self, m: MachineConfig, w: TimeWindow, status_code: str) -> int:
        """sum(cntstatus) for a status * frequency. Ports DBConnection.GetDowntime
        (status '12') and GetAlarmStatusTime (status '13'). History type 2 counts raw
        samples * the raw frequency."""
        from psycopg2 import sql as psql
        if m.history_type == 2:
            freq = self.settings.require_raw_frequency()
            rows = self._q("SELECT count(status) FROM machinerawdata WHERE machineid=%s "
                           "AND timestamp1 BETWEEN %s AND %s AND status=%s",
                           (m.machine_id, self._sec(w.start), self._sec(w.end), status_code))
            return int(rows[0][0] or 0) * int(freq)
        union, params = self._union_days(m.machine_id, w, "status, cntstatus")
        sql_text = psql.SQL("SELECT coalesce(sum(cntstatus) FILTER (WHERE status=%s),0) FROM (") + \
            union + psql.SQL(") t")
        # The outer SELECT's status predicate is the first placeholder in the
        # composed SQL, before every placeholder in the nested daily-view query.
        params = [status_code, *params]
        return int(self._q(sql_text, params)[0][0] or 0) * int(self.settings.frequency_seconds)

    def downtime_seconds_by_code(self, m: MachineConfig, w: TimeWindow) -> Dict[str, int]:
        """Port of DBConnection.GetTotalDowntime / GetDowntimeDetails: status '12' time
        grouped by ``commondowntime`` (history type 2: by ``macro``)."""
        from psycopg2 import sql as psql
        if m.history_type == 2:
            freq = self.settings.require_raw_frequency()
            rows = self._q("SELECT macro, count(status)*%s FROM machinerawdata WHERE machineid=%s "
                           "AND timestamp1 BETWEEN %s AND %s AND status='12' GROUP BY macro",
                           (int(freq), m.machine_id, self._sec(w.start), self._sec(w.end)))
            return {str(r[0]): int(r[1]) for r in rows}
        union, params = self._union_days(m.machine_id, w, "commondowntime, cntstatus",
                                         "status = '12'")
        sql_text = psql.SQL("SELECT commondowntime, sum(cntstatus) FROM (") + union + \
            psql.SQL(") x GROUP BY commondowntime")
        f = int(self.settings.frequency_seconds)
        return {str(r[0]): int(r[1]) * f for r in self._q(sql_text, params)}

    def downtime_seconds_for_code(self, m: MachineConfig, w: TimeWindow, code: str,
                                  history_type: int = 1) -> int:
        """Port of DBConnection.GetTotalDowntimeWithCode (setup '2', load/unload '3')."""
        from psycopg2 import sql as psql
        if history_type == 2:
            freq = self.settings.require_raw_frequency()
            rows = self._q("SELECT count(status)*%s FROM machinerawdata WHERE machineid=%s "
                           "AND timestamp1 BETWEEN %s AND %s AND status='12' AND macro=%s",
                           (int(freq), m.machine_id, self._sec(w.start), self._sec(w.end), code))
            return int(rows[0][0] or 0)
        union, params = self._union_days(m.machine_id, w, "cntstatus",
                                         "status = '12' AND commondowntime = %s",
                                         extra_params=(code,))
        sql_text = psql.SQL("SELECT coalesce(sum(cntstatus),0) FROM (") + union + psql.SQL(") x")
        return int(self._q(sql_text, params)[0][0] or 0) * int(self.settings.frequency_seconds)

    def setup_episode_count(self, m: MachineConfig, w: TimeWindow) -> int:
        """Port of DBConnection.GetNumberOfSetups (gap-and-island over status '12',
        commondowntime '2'). In FactoryDB only one customer report uses it."""
        from psycopg2 import sql as psql
        union, params = self._union_days(
            m.machine_id, w, "starttime, endtime, machineid, status, commondowntime, commondttime")
        sql_text = psql.SQL(
            "SELECT count(status) FROM (SELECT startTime,endTime,q.machineid,status,commondowntime,"
            "downtimetime FROM (SELECT min(starttime) AS starttime, max(endtime) AS endtime, "
            "machineid, status, commondowntime, sum(commondttime) AS downtimetime FROM ("
            "SELECT starttime,endtime,machineid,status,commondowntime,commondttime, "
            "row_number() over(partition by status,commondowntime order by starttime) AS seqnum_d, "
            "row_number() over(order by starttime) AS seqnum FROM (") + union + psql.SQL(
            ") x ORDER BY starttime) t GROUP BY machineid,status,commondowntime,(seqnum - seqnum_d)"
            ") q) a WHERE status='12' AND commondowntime='2'")
        return int(self._q(sql_text, params)[0][0] or 0)

    def production_screen_shift_rows(self, m: MachineConfig, w: TimeWindow,
                                     shift_end: datetime,
                                     known_views: Optional[Sequence[date]] = None,
                                     counter_lookback_start: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Return the source rows used by FactoryDB PartCountQuery for one shift.

        The original controller reads ``next_partcount`` and status counts from
        daily views, filters invalid program markers, collapses contiguous
        program/counter runs, then uses LEAD to form part intervals. This keeps
        that contract in PostgreSQL while allowing the same source-derived daily
        SELECT fallback used by the historical analytics. Only the requested
        shift is read; no application-side copy of the historical table is made.
        """
        from psycopg2 import sql as psql
        cols = ("starttime, machineid, mainprogramname, productid, workorderid, "
                "stdcycletime, next_partcount, status, cntstatus")
        # FactoryDB's main query reads ONLY the shift window; its 5-day look-back is a separate step afterwards that may
        # replace the first row (production_screen._apply_counter_lookback). Reading the look-back days here merged a
        # counter run that crosses the shift start into the run before it, so the shift lost its first part
        # (NOVA-02, 20 Nov 2026, shift A: 220 instead of FactoryDB's 221). ``counter_lookback_start`` is accepted
        # for compatibility and no longer widens the read.
        counter_lookback_start = None
        source_window = TimeWindow(w.start, w.end)
        days = source_window.days()
        present = set(known_views) if known_views is not None else set(self.existing_views(m.machine_id, days))
        daily_parts, daily_params = [], []
        for day in days:
            name = view_name(m.machine_id, day)
            if day in present:
                daily_parts.append(psql.SQL(
                    "SELECT %s::date AS source_view_date, {cols} FROM {view} "
                    "WHERE machineid=%s AND starttime BETWEEN %s AND %s").format(
                        cols=psql.SQL(cols), view=psql.Identifier(name)))
                daily_params.extend([day, m.machine_id, self._sec(source_window.start), self._sec(source_window.end)])
            else:
                inline = psql.SQL(
                    "SELECT generated.* FROM (SELECT %s::date::timestamp AS day_start) AS day_ref "
                    "CROSS JOIN LATERAL ({select}) AS generated").format(
                        select=psql.SQL(_INLINE_DAILY_VIEW_SQL))
                daily_parts.append(psql.SQL(
                    "SELECT %s::date AS source_view_date, daily_rows.* FROM ({inline}) AS daily_rows "
                    "WHERE daily_rows.machineid=%s AND daily_rows.starttime BETWEEN %s AND %s").format(
                        inline=inline))
                daily_params.extend([day, day, m.machine_id, m.machine_id,
                                     self._sec(source_window.start), self._sec(source_window.end)])
        union = psql.SQL(" UNION ALL ").join(daily_parts)
        frequency = int(self.settings.frequency_seconds)
        if counter_lookback_start is not None:
            selection = psql.SQL(
                "current_first AS (SELECT tpct FROM grouped WHERE starttime >= %s "
                "ORDER BY starttime LIMIT 1), "
                "previous AS (SELECT g.* FROM grouped g JOIN current_first f ON g.tpct=f.tpct "
                "WHERE g.starttime < %s ORDER BY g.starttime DESC LIMIT 1), "
                "selected AS (SELECT g.*, FALSE AS is_prior FROM grouped g WHERE g.starttime >= %s "
                "UNION ALL SELECT p.*, TRUE AS is_prior FROM previous p), "
            )
            selection_params = [self._sec(w.start), self._sec(w.start), self._sec(w.start)]
        else:
            selection = psql.SQL("selected AS (SELECT g.*, FALSE AS is_prior FROM grouped g), ")
            selection_params = []
        query = psql.SQL(
            "WITH source_rows AS ({rows}), "
            "part_rows AS (SELECT starttime, source_view_date, machineid, "
            "mainprogramname, productid, workorderid, stdcycletime, "
            "next_partcount::numeric AS tpct, "
            "row_number() OVER (PARTITION BY source_view_date ORDER BY starttime) AS seqnum, "
            "row_number() OVER (PARTITION BY source_view_date, mainprogramname, productid, "
            "workorderid, stdcycletime ORDER BY starttime) AS seqnum_d "
            "FROM source_rows WHERE next_partcount IS NOT NULL "
            "AND mainprogramname NOT IN ('MDI.PRG','B','NA')), "
            # FactoryDB numbers rows per view (seqnum/seqnum_d) but groups the UNION of the shift's views without
            # a view key (PartCountController main query)
            "grouped AS (SELECT machineid, mainprogramname, productid, workorderid, "
            "stdcycletime, tpct, min(starttime) AS starttime "
            "FROM part_rows GROUP BY machineid, mainprogramname, productid, "
            "workorderid, stdcycletime, tpct, (seqnum-seqnum_d)), "
            "{selection}"
            "sequenced AS (SELECT *, lead(starttime) OVER (ORDER BY starttime) AS next_start, "
            "lead(tpct) OVER (ORDER BY starttime) AS next_tpct FROM selected), "
            "intervals AS (SELECT *, coalesce(next_start, %s::timestamp) AS endtime, "
            "coalesce(CASE WHEN next_tpct-tpct < 0 THEN 1 ELSE next_tpct-tpct END,0) AS tpctcount "
            "FROM sequenced) "
            "SELECT i.machineid, i.mainprogramname, i.productid, i.workorderid, i.stdcycletime, "
            "i.starttime, i.endtime, i.endtime-i.starttime AS duratin, i.tpct, i.tpctcount, "
            "coalesce((SELECT sum(s.cntstatus) FILTER (WHERE s.status='11') FROM source_rows s "
            "WHERE s.starttime >= i.starttime AND "
            "((i.is_prior AND s.starttime <= i.endtime) OR (NOT i.is_prior AND s.starttime < i.endtime))),0)*" + str(frequency) + " AS runningtime, "
            "coalesce((SELECT sum(s.cntstatus) FILTER (WHERE s.status!='11') FROM source_rows s "
            "WHERE s.starttime >= i.starttime AND "
            "((i.is_prior AND s.starttime <= i.endtime) OR (NOT i.is_prior AND s.starttime < i.endtime))),0)*" + str(frequency) + " AS othertime "
            "FROM intervals i ORDER BY i.starttime"
        ).format(rows=union, selection=selection)
        params = [*daily_params, *selection_params, self._sec(shift_end)]
        keys = ("machine_id", "program", "product_id", "work_order_id", "standard_cycle_time",
                "starttime", "endtime", "duration", "tpct", "tpctcount", "runningtime", "othertime")
        return [dict(zip(keys, row)) for row in self._q(query, params)]

    def view_day_bundles(self, m: MachineConfig, days: Sequence[date], lo: datetime, hi: datetime,
                         known_views: Optional[Sequence[date]] = None, cut: Optional[dt_time] = None,
                         segments: Optional[Sequence[tuple]] = None):
        """Additive aggregates of FactoryDB's daily view, per VIEW day, in one statement.

        ``segments`` - [(day, key, seg_lo, seg_hi)]: evaluate each view day ONCE and return {str(key): rows} where
        rows equal ``view_day_bundles(m, [day], seg_lo, seg_hi)[day]`` (lo/hi are then ignored). Used to read many
        windows of the same days (e.g. every shift of a month) without re-evaluating a day per window.

        For each day d the rows are exactly those ``_union_days`` reads from d's view (or its inline
        CreateMachineView SELECT): ``machineid = m AND starttime BETWEEN lo AND hi``. Every quantity the
        view-based methods aggregate over a window is a sum over these per-view-day rows, so a window's
        result equals the sum of its view days' bundles (setup islands are merged at day boundaries by
        the caller using the first/last rows). Rows: [kind, k1..k5, v1, t1, t2].

        ``cut`` (a time of day, e.g. the plant day start 07:00) splits every view day into two half-day bundles
        evaluated by the same single statement: ``(d, "am")`` = rows with starttime <= d + cut and ``(d, "pm")`` =
        rows with starttime >= d + cut (both inclusive, exactly as BETWEEN treats a window edge at d + cut). The
        result is then keyed by (day, half) instead of day.
        """
        from psycopg2 import sql as psql
        if segments:
            days = [s[0] for s in segments]
        days = sorted(set(days))
        if not days:
            return {}
        if len(days) > max_inline_view_days():
            raise SourceRangeNeedsDailyViews()
        present = set(known_views) if known_views is not None else set(self.existing_views(m.machine_id, days))
        present_days = [d for d in days if d in present]
        cols = ("starttime, status, cntstatus, commondowntime, alarmcode, cuttingtime_diff, tpct, "
                "yieldcoefficient, mainprogramname, productid, workorderid, stdcycletime")
        lo, hi = (None, None) if segments else (self._sec(lo), self._sec(hi))
        day_hi = {d: hi for d in days}
        if segments:
            # each day is read up to its latest segment end; the row filter below spans every segment
            day_hi = {}
            for d, _, s_lo, s_hi in segments:
                day_hi[d] = max(day_hi.get(d, self._sec(s_hi)), self._sec(s_hi))
            lo = min(self._sec(s[2]) for s in segments)
            hi = max(self._sec(s[3]) for s in segments)
        inline = [d for d in days if d not in present]
        # inline days read their source only as far as rows with starttime <= their hi need (_BOUNDED_DAY_END_SQL)
        parts = [psql.SQL(
            "SELECT day_ref.day_start::date AS vday, {cols} FROM "
            "unnest(%s::date[], %s::timestamp[]) AS day_list(d, hi) CROSS JOIN LATERAL ("
            "SELECT day_list.d::timestamp AS day_start, (" + _BOUNDED_DAY_END_SQL + ") AS day_end) day_ref "
            "CROSS JOIN LATERAL ({select}) AS generated "
            "WHERE generated.machineid = %s AND generated.starttime BETWEEN %s AND %s").format(
                cols=psql.SQL(", ".join("generated." + c.strip() for c in cols.split(","))),
                select=psql.SQL(_BOUNDED_INLINE_DAILY_VIEW_SQL))]
        params: List[Any] = [inline, [day_hi[d] for d in inline], m.machine_id,
                             m.machine_id, m.machine_id, lo, hi]
        for d in present_days:
            parts.append(psql.SQL("SELECT %s::date AS vday, {cols} FROM {view} "
                                  "WHERE machineid = %s AND starttime BETWEEN %s AND %s").format(
                cols=psql.SQL(cols), view=psql.Identifier(view_name(m.machine_id, d))))
            params += [d, m.machine_id, lo, hi]
        maxdiff, cut_max = int(self.settings.max_diff_part_count), int(m.cut_max)
        ok_tpct = f"tpct >= 0 AND tpct < {maxdiff}"
        n = "NULL::text"
        k5 = f"{n}, {n}, {n}, {n}"
        if segments:
            # one evaluation of each view day, its rows assigned to every segment (window) of that day they fall in
            # (inclusive bounds, as BETWEEN treats each window on its own); vday becomes the segment key
            source = ("WITH v0 AS MATERIALIZED ({rows}), v AS MATERIALIZED ("
                      "SELECT s.k AS vday, " + ", ".join("v0." + c.strip() for c in cols.split(",")) + " FROM v0 "
                      "JOIN unnest(%s::date[], %s::text[], %s::timestamp[], %s::timestamp[]) AS s(d, k, lo, hi) "
                      "ON v0.vday = s.d AND v0.starttime BETWEEN s.lo AND s.hi), ")
            params += [[s[0] for s in segments], [str(s[1]) for s in segments],
                       [self._sec(s[2]) for s in segments], [self._sec(s[3]) for s in segments]]
        elif cut is None:
            source = "WITH v AS MATERIALIZED ({rows}), "
        else:
            # one evaluation of the view rows, partitioned into the two halves (vday becomes 'YYYY-MM-DD|am|pm');
            # every aggregate below groups/partitions by vday, so each half is aggregated on its own
            source = ("WITH v0 AS MATERIALIZED ({rows}), v AS MATERIALIZED ("
                      "SELECT vday::text || '|am' AS vday, " + cols + " FROM v0 WHERE starttime <= vday + %s::interval "
                      "UNION ALL SELECT vday::text || '|pm' AS vday, " + cols + " FROM v0 "
                      "WHERE starttime >= vday + %s::interval), ")
            params += [cut.strftime("%H:%M:%S")] * 2
        query = psql.SQL(
            source +
            "isl AS (SELECT vday, status, commondowntime, "
            "row_number() OVER (PARTITION BY vday ORDER BY starttime) - "
            "row_number() OVER (PARTITION BY vday, status, commondowntime ORDER BY starttime) AS grp FROM v), "
            "ends AS (SELECT vday, status, commondowntime, "
            "row_number() OVER (PARTITION BY vday ORDER BY starttime) AS a, "
            "row_number() OVER (PARTITION BY vday ORDER BY starttime DESC) AS z FROM v) "
            "SELECT vday, 'status' AS kind, status AS k1, NULL::text AS k2, NULL::text AS k3, NULL::text AS k4, "
            "NULL::text AS k5, sum(cntstatus)::numeric AS v1, NULL::timestamp AS t1, NULL::timestamp AS t2 "
            "FROM v GROUP BY vday, status "
            "UNION ALL SELECT vday, 'code12', commondowntime, " + k5 + ", sum(cntstatus), NULL, NULL "
            "FROM v WHERE status = '12' GROUP BY vday, commondowntime "
            "UNION ALL SELECT vday, 'alarm', alarmcode, " + k5 + ", count(*), min(starttime), max(starttime) "
            "FROM v WHERE status = '13' AND alarmcode NOT IN ('NA', '-1') GROUP BY vday, alarmcode "
            "UNION ALL SELECT vday, 'rows', " + n + ", " + k5 + ", count(*), NULL, NULL FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'tpt', " + n + ", " + k5 + ", coalesce(sum(cntstatus) FILTER (WHERE status != 'B'), 0), "
            "NULL, NULL FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'tct', " + n + ", " + k5 + ", coalesce(sum(cuttingtime_diff) FILTER (WHERE status = '11' "
            f"AND cuttingtime_diff > 0 AND cuttingtime_diff <= {cut_max}), 0), NULL, NULL FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'tpcty', " + n + ", " + k5 + ", coalesce(sum(tpct * yieldcoefficient) "
            f"FILTER (WHERE {ok_tpct}), 0), NULL, NULL FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'd_ok', " + n + ", " + k5 + f", count(*) FILTER (WHERE {ok_tpct}), NULL, NULL "
            "FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'd_neg', " + n + ", " + k5 + ", count(*) FILTER (WHERE tpct < 0), NULL, NULL "
            "FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'd_big', " + n + ", " + k5 + f", count(*) FILTER (WHERE tpct >= {maxdiff}), NULL, NULL "
            "FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'd_null', " + n + ", " + k5 + ", count(*) FILTER (WHERE tpct IS NULL), NULL, NULL "
            "FROM v GROUP BY vday "
            "UNION ALL SELECT vday, 'sop', mainprogramname::text, productid::text, workorderid::text, stdcycletime::text, "
            f"yieldcoefficient::text, coalesce(sum(tpct) FILTER (WHERE {ok_tpct}), 0), NULL, NULL "
            "FROM v GROUP BY vday, mainprogramname, productid, workorderid, stdcycletime, yieldcoefficient "
            "UNION ALL SELECT vday, 'setup_isl', " + n + ", " + k5 + ", count(DISTINCT grp), NULL, NULL "
            "FROM isl WHERE status = '12' AND commondowntime = '2' GROUP BY vday "
            "UNION ALL SELECT vday, 'first', status, commondowntime, " + f"{n}, {n}, {n}" + ", NULL, NULL, NULL "
            "FROM ends WHERE a = 1 "
            "UNION ALL SELECT vday, 'last', status, commondowntime, " + f"{n}, {n}, {n}" + ", NULL, NULL, NULL "
            "FROM ends WHERE z = 1"
        ).format(rows=psql.SQL(" UNION ALL ").join(parts))
        if segments:
            by_key: Dict[str, List[list]] = {str(s[1]): [] for s in segments}
            for r in self._q(query, params):
                by_key.setdefault(str(r[0]), []).append(list(r[1:]))
            return by_key
        if cut is not None:
            halves: Dict[tuple, List[list]] = {(d, h): [] for d in days for h in ("am", "pm")}
            for r in self._q(query, params):
                day_text, half = str(r[0]).split("|")
                halves.setdefault((date.fromisoformat(day_text), half), []).append(list(r[1:]))
            return halves
        out: Dict[date, List[list]] = {d: [] for d in days}
        for r in self._q(query, params):
            out.setdefault(r[0], []).append(list(r[1:]))
        return out

    def day_fingerprints(self, machine_id: str, days: Sequence[date]) -> Dict[date, tuple]:
        """(raw row count, newest timestamp1) per view day [day, day + 1 day] - detects late-arriving rows.

        One statement; each probe is an index-only range count on (machineid, timestamp1).
        """
        days = sorted(set(days))
        if not days:
            return {}
        rows = self._q(
            "SELECT d.day, f.n, f.newest FROM unnest(%s::date[]) AS d(day) CROSS JOIN LATERAL ("
            "SELECT count(*) AS n, max(h.timestamp1) AS newest FROM machinerealtimehistory h "
            "WHERE h.machineid = %s AND h.timestamp1 >= d.day::timestamp "
            "AND h.timestamp1 <= d.day::timestamp + interval '1 day') f",
            (days, machine_id))
        return {r[0]: (int(r[1]), r[2]) for r in rows}

    def open_half_fingerprint(self, machine_id: str, d: date, cut: dt_time) -> Optional[tuple]:
        """(raw row count, end sample) of the source range that view day d's rows up to d + cut depend on, or
        None while those rows can still change.

        The end sample is the first one at/after the end of cut's 15-minute bucket - the same bound as
        _BOUNDED_DAY_END_SQL. Once it exists, the view rows with starttime <= d + cut are final, except for late
        rows written into [d, end sample], which change this fingerprint. Used for the open (current) day.
        """
        d0 = datetime.combine(d, dt_time())
        rows = self._q(
            "SELECT e.e, (SELECT count(*) FROM machinerealtimehistory h WHERE h.machineid = %s "
            "AND h.timestamp1 >= %s::timestamp AND h.timestamp1 <= e.e) "
            "FROM (SELECT min(b.timestamp1) AS e FROM machinerealtimehistory b WHERE b.machineid = %s "
            "AND b.timestamp1 >= time_bucket('00:15:00'::interval, greatest(%s::timestamp, %s::timestamp)) "
            "+ interval '15 minutes' AND b.timestamp1 <= %s::timestamp + interval '1 day') e",
            (machine_id, d0, machine_id, self._sec(datetime.combine(d, cut)), d0, d0))
        if not rows or rows[0][0] is None:
            return None
        return int(rows[0][1]), rows[0][0]

    def history_rows_exist_many(self, machine_id: str, windows: Sequence[TimeWindow]) -> List[bool]:
        """``history_rows_exist`` for many windows in ONE statement (same inclusive bounds).

        Each probe is an index-bounded EXISTS; TimescaleDB excludes chunks at run time,
        so a whole batch of shifts costs about one round trip instead of one per shift.
        """
        windows = list(windows)
        if not windows:
            return []
        rows = self._q(
            "SELECT b.ord, EXISTS (SELECT 1 FROM machinerealtimehistory h WHERE h.machineid = %s "
            "AND h.timestamp1 BETWEEN b.w_start AND b.w_end) "
            "FROM unnest(%s::timestamp[], %s::timestamp[]) WITH ORDINALITY AS b(w_start, w_end, ord) "
            "ORDER BY b.ord",
            (machine_id, [self._sec(w.start) for w in windows], [self._sec(w.end) for w in windows]))
        return [bool(r[1]) for r in rows]

    def production_screen_rows_batch(self, m: MachineConfig, shifts: Sequence[Dict[str, Any]],
                                     known_views: Optional[Sequence[date]] = None) -> List[List[Dict[str, Any]]]:
        """``production_screen_shift_rows`` for many shifts in ONE statement.

        ``shifts`` items carry ``window`` (TimeWindow), ``shift_end`` and optional
        ``counter_lookback_start`` exactly as the per-shift method takes them. The result
        list is aligned with ``shifts`` and every row equals what the per-shift method
        returns for that shift.

        Why: the per-shift method recomputed FactoryDB's CreateMachineView SELECT for every
        day it touched, once per shift, and the first shift of every day re-read a five-day
        counter look-back - about nine inline daily-view evaluations per calendar day
        (~0.6 s each on HMC-2) plus ~0.2 s planning per statement. Here each daily view is
        evaluated once per batch (MATERIALIZED CTE) and every shift reads its own slice of
        it with the per-shift query's filters, partitions and selection rules.
        """
        shifts = list(shifts)
        if not shifts:
            return []
        from psycopg2 import sql as psql
        cols = ("starttime, machineid, mainprogramname, productid, workorderid, "
                "stdcycletime, next_partcount, status, cntstatus")
        keys_, w_starts, w_ends, shift_ends, src_starts, first_days, last_days, lookbacks = ([] for _ in range(8))
        for n, spec in enumerate(shifts):
            w = spec["window"]
            # only the shift window, as FactoryDB's main query (see production_screen_shift_rows); the look-back is
            # applied afterwards by production_screen._apply_counter_lookback
            lookback = None
            src = TimeWindow(w.start, w.end)
            keys_.append(n)
            w_starts.append(self._sec(w.start))
            w_ends.append(self._sec(w.end))
            shift_ends.append(self._sec(spec["shift_end"]))
            src_starts.append(self._sec(src.start))
            first_days.append(src.days()[0])
            last_days.append(src.days()[-1])
            lookbacks.append(lookback is not None)
        all_days = TimeWindow(min(src_starts), max(w_ends)).days()
        present = (set(known_views) if known_views is not None
                   else set(self.existing_views(m.machine_id, all_days)))
        present_days = [d for d in all_days if d in present]
        lo, hi = min(src_starts), max(w_ends)
        parts = [psql.SQL(
            "SELECT day_ref.day_start::date AS source_view_date, {cols} FROM "
            "generate_series(%s::date::timestamp, %s::date::timestamp, interval '1 day') AS day_ref(day_start) "
            "CROSS JOIN LATERAL ({select}) AS generated "
            "WHERE NOT (day_ref.day_start::date = ANY(%s::date[])) "
            "AND generated.machineid = %s AND generated.starttime BETWEEN %s AND %s").format(
                cols=psql.SQL(", ".join("generated." + c.strip() for c in cols.split(","))),
                select=psql.SQL(_INLINE_DAILY_VIEW_SQL))]
        # placeholder order: series bounds, the inline SELECT's machine id, view-day exclusion, outer filters
        day_params = [all_days[0], all_days[-1], m.machine_id, present_days, m.machine_id, lo, hi]
        for day in present_days:
            parts.append(psql.SQL(
                "SELECT %s::date AS source_view_date, {cols} FROM {view} "
                "WHERE machineid = %s AND starttime BETWEEN %s AND %s").format(
                    cols=psql.SQL(cols), view=psql.Identifier(view_name(m.machine_id, day))))
            day_params.extend([day, m.machine_id, lo, hi])
        frequency = int(self.settings.frequency_seconds)
        query = psql.SQL(
            "WITH shift_defs AS (SELECT * FROM unnest(%s::int[], %s::timestamp[], %s::timestamp[], "
            "%s::timestamp[], %s::timestamp[], %s::date[], %s::date[], %s::boolean[]) "
            "AS sd(shift_key, w_start, w_end, shift_end, src_start, first_day, last_day, has_lookback)), "
            "day_rows AS MATERIALIZED ({rows}), "
            # per-shift source_rows: the same day set and starttime bounds as the per-shift query
            "source_rows AS (SELECT sd.shift_key, r.* FROM shift_defs sd JOIN day_rows r "
            "ON r.source_view_date BETWEEN sd.first_day AND sd.last_day "
            "AND r.starttime BETWEEN sd.src_start AND sd.w_end), "
            "part_rows AS (SELECT shift_key, starttime, source_view_date, machineid, "
            "mainprogramname, productid, workorderid, stdcycletime, next_partcount::numeric AS tpct, "
            "row_number() OVER (PARTITION BY shift_key, source_view_date ORDER BY starttime) AS seqnum, "
            "row_number() OVER (PARTITION BY shift_key, source_view_date, mainprogramname, productid, "
            "workorderid, stdcycletime ORDER BY starttime) AS seqnum_d "
            "FROM source_rows WHERE next_partcount IS NOT NULL "
            "AND mainprogramname NOT IN ('MDI.PRG','B','NA')), "
            "grouped AS (SELECT shift_key, machineid, mainprogramname, productid, "
            "workorderid, stdcycletime, tpct, min(starttime) AS starttime "
            "FROM part_rows GROUP BY shift_key, machineid, mainprogramname, productid, "
            "workorderid, stdcycletime, tpct, (seqnum-seqnum_d)), "
            "current_first AS (SELECT DISTINCT ON (g.shift_key) g.shift_key, g.tpct FROM grouped g "
            "JOIN shift_defs sd ON sd.shift_key = g.shift_key "
            "WHERE sd.has_lookback AND g.starttime >= sd.w_start ORDER BY g.shift_key, g.starttime), "
            "previous AS (SELECT DISTINCT ON (g.shift_key) g.* FROM grouped g "
            "JOIN current_first f ON f.shift_key = g.shift_key AND g.tpct = f.tpct "
            "JOIN shift_defs sd ON sd.shift_key = g.shift_key "
            "WHERE g.starttime < sd.w_start ORDER BY g.shift_key, g.starttime DESC), "
            "selected AS (SELECT g.*, FALSE AS is_prior FROM grouped g "
            "JOIN shift_defs sd ON sd.shift_key = g.shift_key "
            "WHERE NOT sd.has_lookback OR g.starttime >= sd.w_start "
            "UNION ALL SELECT p.*, TRUE AS is_prior FROM previous p), "
            "sequenced AS (SELECT s.*, lead(s.starttime) OVER w AS next_start, "
            "lead(s.tpct) OVER w AS next_tpct FROM selected s "
            "WINDOW w AS (PARTITION BY s.shift_key ORDER BY s.starttime)), "
            "intervals AS (SELECT q.*, coalesce(q.next_start, sd.shift_end) AS endtime, "
            "coalesce(CASE WHEN q.next_tpct-q.tpct < 0 THEN 1 ELSE q.next_tpct-q.tpct END,0) AS tpctcount, "
            "row_number() OVER () AS interval_id "
            "FROM sequenced q JOIN shift_defs sd ON sd.shift_key = q.shift_key) "
            "SELECT i.shift_key, i.machineid, i.mainprogramname, i.productid, i.workorderid, i.stdcycletime, "
            "i.starttime, i.endtime, i.endtime-i.starttime AS duratin, i.tpct, i.tpctcount, "
            "coalesce(sum(s.cntstatus) FILTER (WHERE s.status='11'),0)*" + str(frequency) + " AS runningtime, "
            "coalesce(sum(s.cntstatus) FILTER (WHERE s.status!='11'),0)*" + str(frequency) + " AS othertime "
            "FROM intervals i LEFT JOIN source_rows s ON s.shift_key = i.shift_key "
            "AND s.starttime >= i.starttime AND ((i.is_prior AND s.starttime <= i.endtime) "
            "OR (NOT i.is_prior AND s.starttime < i.endtime)) "
            "GROUP BY i.interval_id, i.shift_key, i.machineid, i.mainprogramname, i.productid, i.workorderid, "
            "i.stdcycletime, i.starttime, i.endtime, i.tpct, i.tpctcount "
            "ORDER BY i.shift_key, i.starttime"
        ).format(rows=psql.SQL(" UNION ALL ").join(parts))
        params = [keys_, w_starts, w_ends, shift_ends, src_starts, first_days, last_days, lookbacks, *day_params]
        keys = ("machine_id", "program", "product_id", "work_order_id", "standard_cycle_time",
                "starttime", "endtime", "duration", "tpct", "tpctcount", "runningtime", "othertime")
        out: List[List[Dict[str, Any]]] = [[] for _ in shifts]
        for row in self._q(query, params):
            out[row[0]].append(dict(zip(keys, row[1:])))
        return out

    PART_COUNT_LOOKBACK_DAYS = 5

    def production_screen_lookback_row(self, m: MachineConfig, day_start: datetime,
                                       first: Dict[str, Any], known_views=None) -> Optional[Dict[str, Any]]:
        """Port of PartCountController's first-shift look-back (k == 0).

        FactoryDB searches the EXISTING daily views of the 5 days before the production day (view dates
        day_start-1 .. day_start-5; never the production day's own view) for the latest row whose
        ``next_partcount`` equals the shift's first part counter, between day_start - 5 days and the first
        row's start. When found, that row REPLACES the shift's first row: start = that row, end = the first
        row's start, tpctcount 0, running/other time summed from those views (other time excludes 'B').
        Returns the replacement row or None (no view, no match)."""
        from psycopg2 import sql as psql
        if first.get("tpct") is None:
            return None
        days = [day_start.date() - timedelta(days=i) for i in range(1, self.PART_COUNT_LOOKBACK_DAYS + 1)]
        # ``known_views``: the existing view days, already read for every look-back of the request in one query
        present_set = set(known_views) if known_views is not None else set(self.existing_views(m.machine_id, days))
        present = [d for d in days if d in present_set]
        if not present:
            return None
        lo, hi = self._sec(day_start - timedelta(days=self.PART_COUNT_LOOKBACK_DAYS)), self._sec(first["starttime"])
        views = [psql.Identifier(view_name(m.machine_id, d)) for d in present]
        match = psql.SQL(" UNION ALL ").join(psql.SQL(
            "SELECT starttime, machineid, mainprogramname, productid, workorderid, stdcycletime, "
            "next_partcount::numeric AS tpct FROM {v} WHERE starttime BETWEEN %s AND %s AND machineid = %s "
            "AND mainprogramname NOT IN ('MDI.PRG','B','NA') AND next_partcount IS NOT NULL "
            "AND next_partcount::numeric = %s").format(v=v) for v in views)
        params: List[Any] = []
        for _ in views:
            params += [lo, hi, m.machine_id, first["tpct"]]
        rows = self._q(psql.SQL("SELECT * FROM (") + match + psql.SQL(") x ORDER BY starttime DESC LIMIT 1"), params)
        if not rows:
            return None
        r = rows[0]
        start, end = r[0], first["starttime"]
        f = int(self.settings.frequency_seconds)
        times = psql.SQL(" UNION ALL ").join(psql.SQL(
            "SELECT coalesce(sum(cntstatus) FILTER (WHERE status = '11'), 0) AS run, "
            "coalesce(sum(cntstatus) FILTER (WHERE status != '11' AND status != 'B'), 0) AS other "
            "FROM {v} WHERE starttime >= %s AND starttime <= %s").format(v=v) for v in views)
        tparams: List[Any] = []
        for _ in views:
            tparams += [start, end]
        run, other = self._q(psql.SQL("SELECT sum(run), sum(other) FROM (") + times + psql.SQL(") t"), tparams)[0]
        return {"machine_id": r[1], "program": r[2], "product_id": r[3], "work_order_id": r[4],
                "standard_cycle_time": r[5], "starttime": start, "endtime": end, "duration": end - start,
                "tpct": r[6], "tpctcount": 0, "runningtime": int(run or 0) * f, "othertime": int(other or 0) * f}

    # -- alarms ---------------------------------------------------------------------
    def alarm_episodes(self, m: MachineConfig, w: TimeWindow, use_orgstatus: str = "auto") -> AlarmEpisodes:
        """Match FactoryDB ``GetAlarmCount`` counting semantics.

        History type 1 counts status-13 daily-view rows excluding NA/-1 codes.
        History type 2 counts FactoryDB's status-13 gap-and-island groups after
        excluding B/-1. FactoryDB uses the stored ``status`` column, not
        ``orgstatus``. Type-1 samples are returned as individual records.
        """
        table = "machinerealtimehistory" if m.history_type == 1 else "machinerawdata"
        t0, t1 = self._sec(w.start), self._sec(w.end)
        stats = self._q(f"SELECT count(*) FROM {table} WHERE machineid = %s AND timestamp1 BETWEEN %s AND %s",
                        (m.machine_id, t0, t1))[0][0]
        if not stats:                                           # nothing recorded: no data, not a failed read
            rows = []
        elif m.history_type == 1:
            rows = self._alarm_rows_t1(m.machine_id, w)
        else:
            rows = self._q(
                "WITH alarm_rows AS (SELECT timestamp1, alarmcode, "
                "row_number() OVER (PARTITION BY alarmcode ORDER BY timestamp1) AS seqnum_d, "
                "row_number() OVER (ORDER BY timestamp1) AS seqnum FROM machinerawdata "
                "WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s AND status='13'), "
                "groups_by_code AS (SELECT alarmcode, seqnum-seqnum_d AS grp, min(timestamp1) AS starttime, "
                "max(timestamp1) AS endtime, count(*) AS samples FROM alarm_rows "
                "GROUP BY alarmcode, seqnum-seqnum_d) "
                "SELECT alarmcode, starttime, endtime, samples FROM groups_by_code "
                "WHERE alarmcode NOT IN ('B', '-1') ORDER BY starttime",
                (m.machine_id, t0, t1))
        eps = tuple(AlarmEpisode(str(r[0]), r[1], r[2], int(r[3])) for r in rows)
        return AlarmEpisodes(eps, "status", "FactoryDB GetAlarmCount reads status", table, int(stats), 0)

    _ALARM_T1_FILTER = "status = '13' AND alarmcode NOT IN ('NA', '-1')"

    def _alarm_rows_t1_union(self, machine_id: str, w: TimeWindow) -> List[tuple]:
        """Type-1 alarm rows from one statement over every view day (the original form; the reference for
        _alarm_rows_t1 and its fallback)."""
        from psycopg2 import sql as psql
        union, params = self._union_days(machine_id, w, "starttime, alarmcode", self._ALARM_T1_FILTER)
        return self._q(psql.SQL("SELECT alarmcode, starttime, starttime, 1 FROM (") + union +
                       psql.SQL(") alarm_rows ORDER BY starttime"), params)

    def _alarm_rows_t1(self, machine_id: str, w: TimeWindow) -> List[tuple]:
        """Type-1 alarm rows (alarmcode, starttime, starttime, 1): the same rows as _alarm_rows_t1_union.

        When the daily views are not all present, every view day's CreateMachineView SELECT is evaluated - one
        day after another inside one statement (~1-1.5 s per day: 7 days took ~10 s, 2026-11-12). Here each day
        is its own statement, run concurrently on short-lived read-only connections (MFGAI_PARALLEL_QUERIES,
        default 4), and each day's source is read only as far as its rows with starttime <= the window end need
        (_BOUNDED_DAY_END_SQL - an edge day ending at the plant day start no longer reads the whole day).
        """
        from concurrent.futures import ThreadPoolExecutor
        from psycopg2 import sql as psql
        days = w.days()
        raw = os.environ.get("MFGAI_PARALLEL_QUERIES", "").strip()
        workers = int(raw) if raw.isdigit() else 4
        if len(days) < 2 or getattr(self, "_connect", None) is None or workers <= 1:
            return self._alarm_rows_t1_union(machine_id, w)
        try:
            present = self.existing_views(machine_id, days)
        except Exception:
            present = []
        if len(present) == len(days):                           # all FactoryDB views exist: read them as before
            return self._alarm_rows_t1_union(machine_id, w)
        if len(days) > max_inline_view_days():
            raise SourceRangeNeedsDailyViews()
        if not self.history_rows_exist(machine_id, w):          # as _inline_daily_relation(check_history=True)
            raise LookupError("FactoryDB daily-view calculation has no historical source rows in this period")
        t0, t1 = self._sec(w.start), self._sec(w.end)
        query = psql.SQL(
            "SELECT day_ref.day_start::date, generated.alarmcode, generated.starttime, generated.starttime, 1 FROM "
            "unnest(%s::date[], %s::timestamp[]) AS day_list(d, hi) CROSS JOIN LATERAL ("
            "SELECT day_list.d::timestamp AS day_start, (" + _BOUNDED_DAY_END_SQL + ") AS day_end) day_ref "
            "CROSS JOIN LATERAL (" + _BOUNDED_INLINE_DAILY_VIEW_SQL + ") AS generated "
            "WHERE generated.machineid = %s AND generated.starttime BETWEEN %s AND %s AND "
            + self._ALARM_T1_FILTER)
        settings, cls, tz = self.settings, type(self), self.plant_timezone

        def run(day_batch):
            # one statement per worker (its days): a statement per day paid planning once per day
            repo = cls(self._connect(), settings, connect=None, plant_timezone=tz, settings_refresh_seconds=1e9)
            try:
                return [(r[0], tuple(r[1:])) for r in repo._q(
                    query, (list(day_batch), [t1] * len(day_batch), machine_id, machine_id, machine_id, t0, t1))]
            finally:
                try:
                    repo._conn.close()
                except Exception:
                    logger.debug("Closing a database connection failed", exc_info=True)

        n = min(workers, len(days))
        try:
            with ThreadPoolExecutor(max_workers=n) as pool:
                parts = list(pool.map(run, [days[i::n] for i in range(n)]))
        except Exception:
            return self._alarm_rows_t1_union(machine_id, w)     # e.g. no spare connection: as before
        rows = [x for part in parts for x in part]
        rows.sort(key=lambda x: (x[1][1], x[0]))                # ORDER BY starttime (ties: view day order)
        return [r for _, r in rows]

    def downtime_settings(self) -> List[DowntimeSetting]:
        rows = self._q("SELECT downtimecode, downtimename, downtimetype FROM downtimesettings "
                       "WHERE downtimecode != 'B' AND enable1 = true ORDER BY downtimecode")
        return [DowntimeSetting(str(r[0]), str(r[1]), int(r[2])) for r in rows]

    def alarm_settings(self, brand_id: int) -> List[AlarmSetting]:
        rows = self._q("SELECT alarmcode, brandid, alarmdesc, ignorealarm FROM alarmsettings "
                       "WHERE brandid = %s", (brand_id,))
        return [AlarmSetting(str(r[0]), int(r[1]), str(r[2] or ""), bool(r[3])) for r in rows]

    # -- rejections ---------------------------------------------------------------
    def rejection_rows(self, machine_id, w, shift_id=None, program=None):
        """rejectioncountdb rows joined with ``rejection`` (DailyUtilController.GetRejectionList)."""
        sql_text = ("SELECT rdb.timestamp1, rdb.rejectedcount, rdb.rejectionname, rj.description, "
                    "rdb.userid, rdb.shiftid, rdb.mainprogramname FROM rejectioncountdb rdb "
                    "JOIN rejection rj ON rdb.rejectionname = rj.rejectionname "
                    "WHERE rdb.machineid=%s AND rdb.timestamp1 BETWEEN %s AND %s")
        params: List[Any] = [machine_id, self._sec(w.start), self._sec(w.end)]
        if shift_id is not None:
            sql_text += " AND rdb.shiftid=%s"
            params.append(shift_id)
        if program is not None:
            sql_text += " AND rdb.mainprogramname=%s"
            params.append(program)
        keys = ("timestamp", "rejected_count", "reason", "description", "user_id",
                "shift_id", "program")
        return [dict(zip(keys, r)) for r in self._q(sql_text + " ORDER BY rdb.timestamp1", params)]

    def rejection_total(self, machine_id, w) -> Optional[int]:
        """Port of DBConnection.GetRejetedCount; None (not 0) when no rows match."""
        rows = self._q("SELECT sum(rejectedcount), count(*) FROM rejectioncountdb "
                       "WHERE machineid=%s AND timestamp1 BETWEEN %s AND %s",
                       (machine_id, self._sec(w.start), self._sec(w.end)))
        return None if not rows or not rows[0][1] else int(rows[0][0])

    def rejection_total_many(self, machine_id, windows: Sequence[TimeWindow]) -> List[Optional[int]]:
        """``rejection_total`` for many windows in ONE statement (same inclusive bounds), aligned with windows."""
        windows = list(windows)
        if not windows:
            return []
        rows = self._q(
            "SELECT w.ord, f.s, f.n FROM unnest(%s::timestamp[], %s::timestamp[]) WITH ORDINALITY AS w(ws, we, ord) "
            "CROSS JOIN LATERAL (SELECT sum(r.rejectedcount) AS s, count(*) AS n FROM rejectioncountdb r "
            "WHERE r.machineid = %s AND r.timestamp1 BETWEEN w.ws AND w.we) f ORDER BY w.ord",
            ([self._sec(w.start) for w in windows], [self._sec(w.end) for w in windows], machine_id))
        out: List[Optional[int]] = [None] * len(windows)
        for ord_, s, n in rows:
            out[int(ord_) - 1] = None if not n else int(s)
        return out

    # -- shifts -------------------------------------------------------------------
    def shift_rows(self) -> List[Dict[str, Any]]:
        """Port of DBConnection.GetShiftDetails: enabled shifts ordered by slno.

        FactoryDB reporting never joins ``shiftmanager`` (UNRESOLVED U-04: which shift
        group applies)."""
        rows = self._q("SELECT slno, shiftname, starttime, endtime, totalhours FROM shiftsettings "
                       "WHERE enable1 = true ORDER BY slno")
        return [{"slno": r[0], "name": r[1], "start": r[2], "end": r[3], "total_hours": r[4]}
                for r in rows]

    # -- current / historical state ------------------------------------------------
    def latest_history_timestamp(self, machine_id: str) -> Optional[datetime]:
        rows = self._q("SELECT max(timestamp1) FROM machinerealtimehistory WHERE machineid=%s",
                       (machine_id,))
        return rows[0][0] if rows else None

    def latest_alarm_history_timestamp(self, m: MachineConfig) -> Optional[datetime]:
        table = "machinerealtimehistory" if m.history_type == 1 else "machinerawdata"
        rows = self._q(f"SELECT max(timestamp1) FROM {table} WHERE machineid=%s", (m.machine_id,))
        return rows[0][0] if rows else None

    def realtime_row(self, machine_id: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT machineid, status, statusduration, alarmcode FROM machinerealtime "
                       "WHERE machineid=%s", (machine_id,))
        if not rows:
            return None
        r = rows[0]
        return {"machine_id": r[0], "status": r[1], "status_duration": r[2], "alarm_code": r[3]}

    def history_status_at(self, machine_id: str, at: datetime) -> Optional[Dict[str, Any]]:
        """Newest machinerealtimehistory row at or before ``at`` (historical state)."""
        rows = self._q("SELECT timestamp1, status, orgstatus, alarmcode FROM machinerealtimehistory "
                       "WHERE machineid=%s AND timestamp1 <= %s ORDER BY timestamp1 DESC LIMIT 1",
                       (machine_id, self._sec(at)))
        if not rows:
            return None
        r = rows[0]
        return {"timestamp": r[0], "status": r[1], "original_status": r[2], "alarm_code": r[3]}

    def status_seconds_by_status(self, m: MachineConfig, w: TimeWindow) -> Dict[str, int]:
        """Seconds spent in each stored status code (sum(cntstatus) * frequency)."""
        from psycopg2 import sql as psql
        if m.history_type == 2:
            freq = self.settings.require_raw_frequency()
            rows = self._q("SELECT status, count(status)*%s FROM machinerawdata WHERE machineid=%s "
                           "AND timestamp1 BETWEEN %s AND %s GROUP BY status",
                           (int(freq), m.machine_id, self._sec(w.start), self._sec(w.end)))
            return {str(r[0]): int(r[1]) for r in rows}
        union, params = self._union_days(m.machine_id, w, "status, cntstatus")
        rows = self._q(psql.SQL("SELECT status, sum(cntstatus) FROM (") + union +
                       psql.SQL(") x GROUP BY status"), params)
        f = int(self.settings.frequency_seconds)
        return {str(r[0]): int(r[1]) * f for r in rows}

    def server_now(self) -> datetime:
        """Current time on the DATABASE server clock (U-20) as a naive timestamp in the plant timezone when
        MFGAI_PLANT_TIMEZONE is configured (U-17); otherwise the database session's local time."""
        if self.plant_timezone:
            return self._q("SELECT (now() AT TIME ZONE %s)", (self.plant_timezone,))[0][0]
        return self._q("SELECT localtimestamp")[0][0]

    def dashboard_rows(self, machine_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Rows of the existing FactoryDB Dashboard query (see dashboard_contract.py)."""
        filt, params = ("AND mr.machineid = %s", (machine_id,)) if machine_id is not None else ("", ())
        rows = self._q(DASHBOARD_SQL.replace("{machine_filter}", filt), params)
        return [{c: normalize_value(v) for c, v in zip(DASHBOARD_COLUMNS, r)} for r in rows]

    def history_date_range(self) -> Optional[Dict[str, Any]]:
        """Earliest/latest date with machine history (None when the table is empty)."""
        rows = self._q("SELECT min(timestamp1), max(timestamp1) FROM machinerealtimehistory")
        if not rows or rows[0][0] is None:
            return None
        return {"min": rows[0][0], "max": rows[0][1]}

    _HISTORY_SOURCES = {1: "machinerealtimehistory", 2: "machinerawdata"}

    def machine_history_bounds(self, machine_id: str) -> Dict[str, Any]:
        """Discover one machine's own historical coverage and say WHY when there is none.

        Returns ``status`` in OK | UNKNOWN_MACHINE | UNSUPPORTED_HISTORY_TYPE | NO_ROWS. Database
        failures are NOT swallowed here: they propagate as sanitised FactoryDataSourceError so a
        timeout / permission / schema problem is never mistaken for "this machine has no history".
        Lookup uses ``devicesettings`` directly (case-insensitive, enabled or not), not the
        reportable catalogue, so a machine missing a group/brand row still gets its bounds.
        """
        machine = self.get_machine(machine_id)
        if machine is None:
            rows = self._q(DEVICE_SETTINGS_SQL + " WHERE lower(machineid) = lower(%s)", (str(machine_id).strip(),))
            machine = self._machine_from_row(rows[0]) if rows else None
        if machine is None:
            return {"status": "UNKNOWN_MACHINE", "machine_id": machine_id, "source": None,
                    "message": f"Machine '{machine_id}' is not configured in FactoryDB devicesettings."}
        source = self._HISTORY_SOURCES.get(machine.history_type)
        if source is None:
            return {"status": "UNSUPPORTED_HISTORY_TYPE", "machine_id": machine.machine_id, "source": None,
                    "history_type": machine.history_type,
                    "message": f"Machine {machine.machine_id} has history type {machine.history_type!r}; "
                               "only types 1 (machinerealtimehistory) and 2 (machinerawdata) are known."}
        rows = self._q(f"SELECT min(timestamp1), max(timestamp1) FROM {source} WHERE machineid=%s",
                       (machine.machine_id,))
        if rows and rows[0][0] is not None:
            return {"status": "OK", "machine_id": machine.machine_id, "source": source,
                    "history_type": machine.history_type, "min": rows[0][0], "max": rows[0][1]}
        other = next(src for t, src in self._HISTORY_SOURCES.items() if src != source)
        other_rows = self._q(f"SELECT 1 FROM {other} WHERE machineid=%s LIMIT 1", (machine.machine_id,))
        hint = (f" Rows for this machine DO exist in {other}, so its configured history type "
                f"({machine.history_type}) may not match where its data is stored." if other_rows else "")
        return {"status": "NO_ROWS", "machine_id": machine.machine_id, "source": source,
                "history_type": machine.history_type, "other_source_has_rows": bool(other_rows),
                "message": f"No rows exist in {source} for machine {machine.machine_id}.{hint}"}

    def history_bounds_in_window(self, machine_id: str, w: TimeWindow) -> Optional[Dict[str, Any]]:
        """First and last recorded timestamp of one machine inside ``w`` (inclusive bounds), or None.

        Index-bounded (machineid, timestamp1) min/max: used to establish each machine's recorded span inside a
        requested period for coverage-aware comparisons. Read-only; the configured history source is used."""
        machine = self.get_machine(machine_id)
        source = self._HISTORY_SOURCES.get(machine.history_type) if machine is not None else None
        if source is None:
            return None
        rows = self._q(f"SELECT min(timestamp1), max(timestamp1) FROM {source} "
                       "WHERE machineid = %s AND timestamp1 BETWEEN %s AND %s",
                       (machine.machine_id, self._sec(w.start), self._sec(w.end)))
        if not rows or rows[0][0] is None:
            return None
        return {"min": rows[0][0], "max": rows[0][1], "source": source}

    def machine_history_date_range(self, machine_id: str) -> Optional[Dict[str, Any]]:
        """Back-compat wrapper: bounds when coverage exists, else None (see machine_history_bounds)."""
        b = self.machine_history_bounds(machine_id)
        return {"min": b["min"], "max": b["max"], "source": b["source"]} if b["status"] == "OK" else None

    # -- ERP orders -----------------------------------------------------------------
    def _relation_lookup(self, table: str):
        """Resolve the relation an unqualified query will see on this search_path.

        Catalog lookup includes ordinary/partitioned tables, views and materialized views.
        ``pg_table_is_visible`` mirrors PostgreSQL's unqualified-name resolution and avoids
        current_schema() falsely hiding relations in another active search_path schema.
        """
        return self._q(
            "SELECT n.nspname, c.relname, c.relkind, pg_table_is_visible(c.oid) "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE lower(c.relname)=lower(%s) AND c.relkind IN ('r','p','v','m','f') "
            "AND n.nspname NOT IN ('pg_catalog','information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%%' "
            "ORDER BY pg_table_is_visible(c.oid) DESC, n.nspname LIMIT 1", (table,))

    def _columns(self, table: str) -> set:
        relation = self._relation_lookup(table)
        if not relation or not relation[0][3]:
            return set()
        schema, relname = relation[0][0], relation[0][1]
        rows = self._q("SELECT column_name FROM information_schema.columns "
                       "WHERE table_name = %s AND table_schema = %s", (relname, schema))
        return {r[0] for r in rows}

    def _table_exists(self, table: str) -> bool:
        relation = self._relation_lookup(table)
        return bool(relation and relation[0][3])

    def _relation_diagnostic(self, table: str) -> str:
        relation = self._relation_lookup(table)
        if relation:
            return f"{table} (exists in schema {relation[0][0]} but is not visible on search_path)"
        return f"{table} (not found in connected database)"

    def _public_relation_exists(self, table: str) -> bool:
        rows = self._q(
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname='public' "
            "AND lower(c.relname)=lower(%s) AND c.relkind IN ('r','p','v','m','f') LIMIT 1", (table,))
        return bool(rows)

    def _public_columns(self, table: str) -> set:
        rows = self._q("SELECT column_name FROM information_schema.columns "
                       "WHERE table_name=%s AND table_schema='public'", (table,))
        return {r[0] for r in rows}

    def order_missing_columns(self) -> List[str]:
        missing_tables = [f"{name} (not present in public schema)" for name in
                          ("productioninfile", "productionoutfile", "workcentre")
                          if not self._public_relation_exists(name)]
        if missing_tables:
            return [f"{name} (table missing)" for name in missing_tables]
        have_i, have_o = self._public_columns("productioninfile"), self._public_columns("productionoutfile")
        return ([f"productioninfile.{c}" for c in self.ORDER_INPUT_COLS if c not in have_i] +
                [f"productionoutfile.{c}" for c in self.ORDER_OUTPUT_COLS if c not in have_o])

    def production_output_rows(self, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Read execution output rows without requiring imported ERP input tables.

        Date bounds are inclusive calendar dates. The selected date axis is
        chosen from this fixed allow-list, never interpolated from user text.
        """
        machine_ids = list(dict.fromkeys(filters.get("machine_ids") or []))
        if not machine_ids:
            raise ValueError("Production-output queries require an authorized machine scope")
        basis_columns = {
            "planned_date": "op.sctplandate",
            "execution_start": "op.sctstartexecution",
            "execution_finish": "op.sctfinishexecution",
            # execution start, else finish, else planned date (all timestamp-comparable)
            "record_period": "COALESCE(op.sctstartexecution, op.sctfinishexecution, op.sctplandate::timestamp)",
        }
        basis = filters.get("date_basis")
        start_date, end_date = filters.get("start_date"), filters.get("end_date")
        if basis is not None and basis not in basis_columns:
            raise ValueError("date_basis must be planned_date, execution_start, execution_finish or record_period")
        if bool(start_date) != bool(end_date):
            raise ValueError("Provide both start_date and end_date for production-output filtering")
        if start_date and basis not in basis_columns:
            raise ValueError("date_basis must be planned_date, execution_start, execution_finish or record_period")
        if not self._public_relation_exists("productionoutfile") or not self._public_relation_exists("workcentre"):
            missing = [self._relation_diagnostic(name) for name in ("productionoutfile", "workcentre")
                       if not self._public_relation_exists(name)]
            raise SourceSchemaMismatch("Required FactoryDB production-output relation(s) are unavailable: "
                                       + ", ".join(missing) + ".")
        have_output = self._public_columns("productionoutfile")
        have_wc = self._public_columns("workcentre")
        required_output = {"pocode", "picode", "sctplandate", "sctworkcentercode", "sctstartexecution",
                           "sctfinishexecution", "sctpartoutputproductionqty", "sctrejectionqty", "sctstatus"}
        required_wc = {"code", "machinename", "description", "type1", "machineid"}
        missing_columns = ([f"productionoutfile.{name}" for name in sorted(required_output - have_output)] +
                           [f"workcentre.{name}" for name in sorted(required_wc - have_wc)])
        if missing_columns:
            raise SourceSchemaMismatch("Required FactoryDB production-output columns are missing: "
                                       + ", ".join(missing_columns) + ".")
        where = ["wc.machineid = ANY(%s)"]
        params: List[Any] = [machine_ids]
        if start_date:
            date_column = basis_columns[basis]
            where.append(f"{date_column} >= %s::date AND {date_column} < (%s::date + interval '1 day')")
            params.extend([start_date, end_date])
        if filters.get("status") is not None:
            where.append("op.sctstatus = %s")
            params.append(int(filters["status"]))
        # The service asks for one look-ahead row to distinguish an exactly
        # full page from a truncated one.
        limit = max(1, min(int(filters.get("limit", 100)), 1001))
        order_column = basis_columns.get(basis, "op.sctstartexecution")
        sql_text = (
            "SELECT op.pocode, op.picode, op.sctplandate, op.sctworkcentercode, "
            "op.sctstartexecution, op.sctfinishexecution, op.sctpartoutputproductionqty, "
            "op.sctrejectionqty, op.sctstatus, wc.machineid AS machine_id, "
            "wc.machinename AS machine_name, wc.code AS workcentre_code, "
            "wc.machinename AS workcentre_name, wc.description AS workcentre_description, "
            "wc.type1 AS workcentre_type "
            "FROM public.productionoutfile op JOIN public.workcentre wc ON op.sctworkcentercode = wc.code "
            "WHERE " + " AND ".join(where) +
            f" ORDER BY {order_column} DESC NULLS LAST, op.pocode DESC LIMIT %s"
        )
        keys = ["pocode", "picode", "sctplandate", "sctworkcentercode", "sctstartexecution",
                "sctfinishexecution", "sctpartoutputproductionqty", "sctrejectionqty", "sctstatus",
                "machine_id", "machine_name", "workcentre_code", "workcentre_name",
                "workcentre_description", "workcentre_type"]
        return [dict(zip(keys, row)) for row in self._q(sql_text, params + [limit])]

    #: A task belongs to the period of its execution start, else its execution finish, else its planned date.
    #: FactoryDB stores .NET MinValue (0001-01-01) for "not started/finished", which is not a date.
    TASK_RECORD_PERIOD_SQL = ("COALESCE(CASE WHEN op.sctstartexecution > '0002-01-01' THEN op.sctstartexecution END, "
                              "CASE WHEN op.sctfinishexecution > '0002-01-01' THEN op.sctfinishexecution END, "
                              "op.sctplandate)")

    def task_period_bounds(self, machine_ids: List[str]):
        """(first, last) task date recorded for these machines, or None when they have no dated task."""
        ids = list(dict.fromkeys(machine_ids or []))
        if not ids:
            return None
        rows = self._q(f"SELECT min({self.TASK_RECORD_PERIOD_SQL}), max({self.TASK_RECORD_PERIOD_SQL}) "
                       "FROM public.productionoutfile op JOIN public.workcentre wc "
                       "ON op.sctworkcentercode = wc.code WHERE wc.machineid = ANY(%s)", [ids])
        return (rows[0][0], rows[0][1]) if rows and rows[0][0] is not None else None

    def order_rows(self, filters: Dict[str, Any]) -> List[Dict[str, Any]]:
        """ERP order/task rows from the existing FactoryDB tables. Joins mirror
        ProductionFileController (productioninfile ip, productionoutfile op on picode,
        workcentre wc on sctworkcentercode = code). Columns missing from the deployed
        schema come back as NULL and are listed by ``order_missing_columns``.
        ``input_only`` / ``unassigned`` read productioninfile alone."""
        task_listing = bool(filters.get("tasks_only"))
        required_tables = (("productioninfile",) if filters.get("input_only") or filters.get("unassigned")
                           else ("productionoutfile", "workcentre") if task_listing
                           else ("productioninfile", "productionoutfile", "workcentre"))
        missing_tables = [f"{name} (not present in public schema)" for name in required_tables
                          if not self._public_relation_exists(name)]
        if missing_tables:
            # Do not let a missing ERP relation turn into an opaque SQL failure
            # or a misleading empty result. No substitute source is inferred.
            raise SourceSchemaMismatch(
                "Required FactoryDB ERP relation(s) are unavailable to unqualified queries: "
                + ", ".join(missing_tables) + "."
            )
        if task_listing:
            # FactoryDB's execution table and work-centre mapping are independently
            # sufficient to list execution tasks. ERP order fields remain NULL;
            # do not infer them from picode or drop this source limitation.
            machine_ids = list(dict.fromkeys(filters.get("machine_ids") or []))
            if not machine_ids:
                raise ValueError("Task listing requires an authorized machine scope")
            have_o = self._public_columns("productionoutfile")
            required_output = {"pocode", "sctworkcentercode", "sctstatus",
                               "sctstartexecution", "sctfinishexecution",
                               "sctpartoutputproductionqty", "sctrejectionqty"}
            required_wc = {"code", "machineid", "machinename"}
            missing = ([f"productionoutfile.{c}" for c in sorted(required_output - have_o)] +
                       [f"workcentre.{c}" for c in sorted(required_wc - self._public_columns("workcentre"))])
            if missing:
                raise SourceSchemaMismatch("Required FactoryDB task columns are missing: " + ", ".join(missing) + ".")
            # The ERP input table is optional for a task listing: when it exists, each task keeps its order, material
            # and planned quantity through a LEFT JOIN on picode (a task without an input row stays listed with
            # NULL order fields). Previously the order fields were always NULL here, even with productioninfile
            # present (2026-11-06: all 16 VC-38 task rows have an input row).
            has_input = self._public_relation_exists("productioninfile")
            have_i = self._public_columns("productioninfile") if has_input else set()
            sel_i = [f"ip.{c} AS {c}" if c in have_i else "NULL AS " + c for c in self.ORDER_INPUT_COLS]
            input_join = " LEFT JOIN public.productioninfile ip ON op.picode = ip.picode" if has_input else ""
            sel_o = [f"op.{c} AS {c}" if c in have_o else f"NULL AS {c}" for c in self.ORDER_OUTPUT_COLS]
            where_sql = ["wc.machineid = ANY(%s)"]
            params: List[Any] = [machine_ids]
            date_columns = {"planned_date": "sctplandate", "execution_start": "sctstartexecution",
                            "execution_finish": "sctfinishexecution"}
            date_basis = filters.get("date_basis")
            if filters.get("start_date") and date_basis == "record_period":
                where_sql.append(f"{self.TASK_RECORD_PERIOD_SQL} >= %s::date AND "
                                 f"{self.TASK_RECORD_PERIOD_SQL} < (%s::date + interval '1 day')")
                params.extend([filters["start_date"], filters["end_date"]])
            if filters.get("start_date") and date_basis in date_columns:
                col = date_columns[date_basis]
                if col not in have_o:
                    raise SourceSchemaMismatch(f"Required FactoryDB task date column productionoutfile.{col} is missing.")
                where_sql.append(f"op.{col} >= %s::date AND op.{col} < (%s::date + interval '1 day')")
                params.extend([filters["start_date"], filters["end_date"]])
            if filters.get("status") is not None:
                where_sql.append("op.sctstatus = %s")
                params.append(int(filters["status"]))
            limit = max(1, min(int(filters.get("limit", 200)), 1001))
            sql_text = ("SELECT " + ", ".join(sel_i + sel_o) + ", wc.machineid AS machine_id, "
                        "wc.machinename AS workcentre_name "
                        "FROM public.productionoutfile op JOIN public.workcentre wc "
                        "ON op.sctworkcentercode = wc.code" + input_join + " WHERE " + " AND ".join(where_sql) +
                        " ORDER BY op.sctstartexecution DESC, op.pocode DESC LIMIT %s")
            keys = list(self.ORDER_INPUT_COLS) + list(self.ORDER_OUTPUT_COLS) + ["machine_id", "workcentre_name"]
            return [dict(zip(keys, r)) for r in self._q(sql_text, params + [limit])]
        have_i, have_o = self._public_columns("productioninfile"), self._public_columns("productionoutfile")
        sel_i = [f"ip.{c} AS {c}" if c in have_i else f"NULL AS {c}" for c in self.ORDER_INPUT_COLS]
        limit = max(1, min(int(filters.get("limit", 200)), 1001))
        params: List[Any] = []
        if filters.get("input_only") or filters.get("unassigned"):
            where = []
            if filters.get("unassigned"):
                where.append("ip.assigned = false AND ip.closed = false")
            if filters.get("order") is not None:
                where.append("ip.sapproductionorder = %s")
                params.append(str(filters["order"]))
            sql_text = ("SELECT " + ", ".join(sel_i) + " FROM public.productioninfile ip" +
                        (" WHERE " + " AND ".join(where) if where else "") +
                        " ORDER BY ip.picode LIMIT %s")
            return [dict(zip(self.ORDER_INPUT_COLS, r)) for r in self._q(sql_text, params + [limit])]
        sel_o = [f"op.{c} AS {c}" if c in have_o else f"NULL AS {c}" for c in self.ORDER_OUTPUT_COLS]
        where_sql = []
        if filters.get("order") is not None:
            where_sql.append("ip.sapproductionorder = %s")
            params.append(str(filters["order"]))
        if filters.get("machine_id") is not None:
            where_sql.append("wc.machineid = %s")
            params.append(filters["machine_id"])
        if filters.get("machine_ids") is not None:
            machine_ids = list(dict.fromkeys(filters["machine_ids"]))
            if not machine_ids:
                return []
            where_sql.append("wc.machineid = ANY(%s)")
            params.append(machine_ids)
        if filters.get("status") is not None:
            where_sql.append("op.sctstatus = %s")
            params.append(int(filters["status"]))
        if filters.get("picode") is not None:
            where_sql.append("ip.picode = %s")
            params.append(filters["picode"])
        date_columns = {"planned_date": "sctplandate", "execution_start": "sctstartexecution",
                        "execution_finish": "sctfinishexecution"}
        date_basis = filters.get("date_basis")
        if filters.get("start_date") and date_basis == "record_period":
            where_sql.append(f"{self.TASK_RECORD_PERIOD_SQL} >= %s::date AND "
                             f"{self.TASK_RECORD_PERIOD_SQL} < (%s::date + interval '1 day')")
            params.extend([filters["start_date"], filters["end_date"]])
        if filters.get("start_date") and date_basis in date_columns:
            col = date_columns[date_basis]
            if col not in have_o:
                raise SourceSchemaMismatch(f"Required FactoryDB task date column productionoutfile.{col} is missing.")
            where_sql.append(f"op.{col} >= %s::date AND op.{col} < (%s::date + interval '1 day')")
            params.extend([filters["start_date"], filters["end_date"]])
        w = filters.get("window")
        if w is not None:
            where_sql.append("op.sctstartexecution <= %s AND coalesce(op.sctfinishexecution, "
                             "'infinity'::timestamp) >= %s")
            params += [self._sec(w.end), self._sec(w.start)]
        sql_text = ("SELECT " + ", ".join(sel_i + sel_o) + ", wc.machineid AS machine_id, "
                    "wc.machinename AS workcentre_name "
                    "FROM public.productionoutfile op JOIN public.productioninfile ip ON op.picode = ip.picode "
                    "LEFT JOIN public.workcentre wc ON op.sctworkcentercode = wc.code" +
                    (" WHERE " + " AND ".join(where_sql) if where_sql else "") +
                    # "latest": most recent FactoryDB execution start first (verified execution timestamp; .NET MinValue
                    # = not started -> last). FactoryDB stores no order creation date, so nothing else orders orders.
                    (" ORDER BY CASE WHEN op.sctstartexecution > '0002-01-01' THEN op.sctstartexecution END "
                     "DESC NULLS LAST, op.pocode DESC LIMIT %s" if filters.get("order_by") == "execution_start"
                     else " ORDER BY op.pocode LIMIT %s"))
        keys = list(self.ORDER_INPUT_COLS) + list(self.ORDER_OUTPUT_COLS) + ["machine_id", "workcentre_name"]
        return [dict(zip(keys, r)) for r in self._q(sql_text, params + [limit])]
