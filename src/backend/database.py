"""Connection helper for FactoryDB-owned and MFGAI service-account data.

Every connection targets the existing FactoryDB database configured by
``MFGAI_FACTORY_DSN``. Manufacturing readers use their own read-only session
factory in ``factory_data.factory``. MFGAI-owned service-account SQL is explicitly
qualified under ``mfgai_app`` and needs only that schema's narrow grants.
"""
from __future__ import annotations

import os

from factory_data import connection_policy
from factory_data.errors import FactoryConfigurationError


class FactoryDatabaseNotConfigured(RuntimeError):
    """Raised when the single FactoryDB PostgreSQL database is not configured."""


def get_connection(*, readonly=True):
    dsn = os.environ.get("MFGAI_FACTORY_DSN", "").strip()
    if not dsn:
        raise FactoryDatabaseNotConfigured("MFGAI_FACTORY_DSN must point to the existing FactoryDB PostgreSQL database.")
    # Same connection policy as the manufacturing reader: configured timeout/TLS, no unencrypted remote, no superuser.
    # A policy violation is raised as-is (a fixed, secret-free message naming the setting to change).
    kwargs = connection_policy.connect_kwargs(os.environ, "MFGAI_FACTORY")
    connection_policy.check_transport(dsn, os.environ, "MFGAI_FACTORY")
    conn = None
    try:
        import psycopg2
        conn = psycopg2.connect(dsn, **kwargs)
        conn.set_session(readonly=readonly, autocommit=False)
        with conn.cursor() as cur:
            # Refuse misconfiguration against another database, especially an
            # accidental second app database. Verify identity without touching data.
            cur.execute("SELECT current_database()")
            identity = cur.fetchone()
            if not identity or str(identity[0]).casefold() != "factory":
                raise RuntimeError("Configured PostgreSQL database is not factory")
            connection_policy.check_role(cur, dsn, os.environ, "MFGAI_FACTORY")
            # Public manufacturing relations remain addressable. MFGAI-owned
            # objects are always schema-qualified and never added to search_path.
            cur.execute("SET search_path TO public, pg_catalog")
            timeout = os.environ.get("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "30000")
            if not timeout.isdigit() or not 100 <= int(timeout) <= 600000:      # same range as factory_data.factory
                raise ValueError("Invalid FactoryDB statement timeout")
            cur.execute("SET statement_timeout = %s", (int(timeout),))
        conn.commit()
        return conn
    except (FactoryDatabaseNotConfigured, FactoryConfigurationError):
        if conn is not None:
            conn.close()
        raise
    except Exception:
        if conn is not None:
            conn.close()
        # Driver messages may contain a credential-bearing DSN.
        raise RuntimeError("The FactoryDB PostgreSQL database is unavailable.") from None
