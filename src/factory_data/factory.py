"""Build the FactoryDB data-source objects from environment configuration.

Nothing is logged or echoed that could contain a secret; every failure is a sanitised
:class:`factory_data.errors.FactoryDataSourceError`. There is NO fallback to any other database.

Environment variables
---------------------
MFGAI_FACTORY_DSN                  libpq connection string or URI of the FactoryDB PostgreSQL database, e.g.
                                    ``host=<POSTGRES_SERVER_IP> port=5432 dbname=<DATABASE_NAME> user=<READ_ONLY_USER> password=<PASSWORD>``
                                    (template only). The database is normally on ANOTHER machine: use its
                                    LAN IP / resolvable host name, not 127.0.0.1, unless PostgreSQL runs on
                                    the same machine as the chatbot. Keep it out of source control.
MFGAI_FACTORY_CONNECT_TIMEOUT      seconds to wait for the server (default 5, allowed 1-120).
MFGAI_FACTORY_SSLMODE / _SSLROOTCERT  TLS for a remote server; a remote host without TLS is refused
                                    (see factory_data/connection_policy.py, which also refuses superuser roles).
MFGAI_FACTORY_STATEMENT_TIMEOUT_MS per-query limit (default 30000, allowed 100-600000).
MFGAI_FACTORY_WORK_MEM_MB          per-session work_mem in MB (default 32, 0 = server default, max 1024).
MFGAI_PLANT_TIMEZONE               IANA name of the plant's time zone (e.g. ``Asia/Tokyo``): the reference zone of
                                    FactoryDB's timezone-naive timestamps and of "now". Not set = the database session's
                                    local time is used and results say so. The zone is NOT guessed (U-17).
MFGAI_SETTINGS_REFRESH_SECONDS     how often FactoryDB settings are re-read (default 30, 0 = every calculation).
MFGAI_LIVE_STATUS                  database | disabled   (default: disabled)
MFGAI_REQUEST_BUNDLES              on | off (default on): share one daily-view evaluation per request window.
MFGAI_MAX_ONLINE_VIEW_DAYS         view days evaluated on demand per window (default 93).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Callable, Mapping, Optional

from .dashboard_source import PostgresDashboardSource
from .errors import (FactoryConfigurationError, FactoryDataSourceError, SourceInvalidConfiguration,
                     SourceNotConfigured, classify)
from . import connection_policy
from .live_provider import (DashboardLiveStatusProvider, LiveStatusProvider,
                            UnavailableLiveStatusProvider)
from .postgres_repository import PostgresRepository
from .service import ManufacturingService
from .settings import load_settings

__all__ = ["FactoryConfigurationError", "build_repository_from_env", "build_live_provider_from_env",
           "build_service_from_env"]

LIVE_MODES = ("database", "disabled")
# Per-session sort/hash memory for the read-only FactoryDB connection (0 = keep the server default).
DEFAULT_WORK_MEM_MB = 32


def _int(env, name: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(name)
    if raw in (None, ""):
        return default
    try:
        v = int(raw)
    except ValueError:
        raise SourceInvalidConfiguration(f"{name} must be a whole number.") from None
    if not lo <= v <= hi:
        raise SourceInvalidConfiguration(f"{name} must be between {lo} and {hi}.")
    return v


def live_mode(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    mode = (env.get("MFGAI_LIVE_STATUS") or "disabled").strip().lower()
    if mode == "simulated":
        raise SourceInvalidConfiguration("MFGAI_LIVE_STATUS=simulated is no longer supported: machine data comes "
                                         "from the simulator on the database server. Use MFGAI_LIVE_STATUS=database.")
    if mode not in LIVE_MODES:
        raise SourceInvalidConfiguration("MFGAI_LIVE_STATUS must be one of: database, disabled.")
    return mode


# The only database the application may read. Deliberately not an environment setting: the integration tests
# replace this name in code, and only for their own verified test database.
FACTORY_DATABASE = "factory"


def _connector(env: Mapping[str, str]) -> Callable:
    dsn = env.get("MFGAI_FACTORY_DSN")
    if not dsn or not dsn.strip():
        raise SourceNotConfigured()
    kwargs = connection_policy.connect_kwargs(env, "MFGAI_FACTORY")      # connect timeout, TLS options
    connection_policy.check_transport(dsn, env, "MFGAI_FACTORY")
    stmt_ms = _int(env, "MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", 30000, 100, 600000)
    work_mem_mb = _int(env, "MFGAI_FACTORY_WORK_MEM_MB", DEFAULT_WORK_MEM_MB, 0, 1024)

    def connect():
        conn = None
        try:
            import psycopg2
            conn = psycopg2.connect(dsn, **kwargs)
            conn.set_session(readonly=True, autocommit=False)        # read-only session
            with conn.cursor() as cur:
                cur.execute("SELECT current_database()")
                identity = cur.fetchone()
                if not identity or str(identity[0]).casefold() != FACTORY_DATABASE:
                    raise SourceInvalidConfiguration("MFGAI_FACTORY_DSN must target the existing factory database.")
                connection_policy.check_role(cur, dsn, env, "MFGAI_FACTORY")
                cur.execute("SET statement_timeout = %s", (stmt_ms,))
                if work_mem_mb:
                    # Session-only setting (no server/schema change). FactoryDB's daily-view SELECT sorts
                    # ~16k wide rows per machine-day; at the server default (4 MB) every sort and the
                    # 67-column GROUP BY spill to disk. Measured on HMC-2, 14 days: 0.65 s/day at 4 MB,
                    # 0.37 s/day at 16-256 MB (identical results).
                    cur.execute("SET work_mem = %s", (f"{work_mem_mb}MB",))
            conn.commit()
            return conn
        except FactoryDataSourceError:
            if conn is not None:
                conn.close()
            raise
        except Exception as exc:
            if conn is not None:
                conn.close()
            raise classify(exc) from None                            # sanitised; no chaining
    return connect


def build_repository_from_env(env: Optional[Mapping[str, str]] = None) -> PostgresRepository:
    env = os.environ if env is None else env
    connect = _connector(env)
    conn = connect()
    try:
        stale = env.get("MFGAI_LIVE_STALE_AFTER_SECONDS")
        mult = env.get("MFGAI_LIVE_STALE_MULTIPLIER", "3")
        try:
            stale_v = int(stale) if stale else None
            mult_v = float(mult)
        except ValueError:
            raise SourceInvalidConfiguration("The live-status freshness settings must be numbers.") from None
        settings = load_settings(conn, stale_after_seconds=stale_v, stale_multiplier=mult_v)
    except FactoryDataSourceError:
        conn.close()
        raise
    except Exception as exc:
        conn.close()
        raise classify(exc) from None
    tz = (env.get("MFGAI_PLANT_TIMEZONE") or "").strip() or None
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:
            conn.close()
            raise SourceInvalidConfiguration("MFGAI_PLANT_TIMEZONE is not a valid IANA time zone name "
                                             "(on Windows install the 'tzdata' package).") from None
    try:
        refresh = float(env.get("MFGAI_SETTINGS_REFRESH_SECONDS", "30"))
        if refresh < 0:
            raise ValueError
    except ValueError:
        conn.close()
        raise SourceInvalidConfiguration("MFGAI_SETTINGS_REFRESH_SECONDS must be a number >= 0.") from None
    return PostgresRepository(conn, settings, connect=connect, plant_timezone=tz, settings_refresh_seconds=refresh)


def build_live_provider_from_env(env: Optional[Mapping[str, str]] = None,
                                 repo: Optional[PostgresRepository] = None) -> LiveStatusProvider:
    """Choose the machine-status source explicitly (``MFGAI_LIVE_STATUS``). Never silent."""
    env = os.environ if env is None else env
    mode = live_mode(env)
    if mode == "disabled":
        return UnavailableLiveStatusProvider()
    if repo is None:
        raise SourceNotConfigured("Database machine status needs the configured MFGAI_FACTORY_DSN.")
    # Freshness is measured on the DATABASE clock (repo.server_now), the same clock the OEE in-progress rule uses
    # and the one FactoryDB's timestamps are written against; the MFGAI host clock may differ from it.
    return DashboardLiveStatusProvider(PostgresDashboardSource(repo), repo=repo, settings=repo.settings,
                                       now=getattr(repo, "server_now", None) or datetime.now)


def build_service_from_env(env: Optional[Mapping[str, str]] = None) -> ManufacturingService:
    env = os.environ if env is None else env
    repo = build_repository_from_env(env)
    from .aggregates import AggregatedRepository, build_store_from_env
    store = build_store_from_env(env)
    if store is not None:
        # MFGAI-owned persistent aggregates in mfgai_app (separate writable role; FactoryDB stays read-only).
        repo = AggregatedRepository(repo, store)
    elif (env.get("MFGAI_REQUEST_BUNDLES") or "on").strip().casefold() not in {"off", "0", "false", "no"}:
        # No persistent store: evaluate FactoryDB's daily view once per request window and derive every
        # view-based metric from it (was: one full evaluation per metric, 7x for OEE). Nothing is written.
        from .request_bundles import RequestBundledRepository
        repo = RequestBundledRepository(repo)
    return ManufacturingService(repo, build_live_provider_from_env(env, repo))
