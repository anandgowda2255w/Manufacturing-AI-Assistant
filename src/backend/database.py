"""Connection helper for DigiFAC-owned and COSMOS service-account data.

Every connection targets the existing DigiFAC database configured by
``COSMOS_DIGIFAC_DSN``. Manufacturing readers use their own read-only session
factory in ``digifac.factory``. COSMOS-owned service-account SQL is explicitly
qualified under ``cosmos_app`` and needs only that schema's narrow grants.
"""
from __future__ import annotations

import os

from digifac import connection_policy
from digifac.errors import DigiFacConfigurationError


class DigiFacDatabaseNotConfigured(RuntimeError):
    """Raised when the single DigiFAC PostgreSQL database is not configured."""


def get_connection(*, readonly=True):
    dsn = os.environ.get("COSMOS_DIGIFAC_DSN", "").strip()
    if not dsn:
        raise DigiFacDatabaseNotConfigured("COSMOS_DIGIFAC_DSN must point to the existing DigiFAC PostgreSQL database.")
    # Same connection policy as the manufacturing reader: configured timeout/TLS, no unencrypted remote, no superuser.
    # A policy violation is raised as-is (a fixed, secret-free message naming the setting to change).
    kwargs = connection_policy.connect_kwargs(os.environ, "COSMOS_DIGIFAC")
    connection_policy.check_transport(dsn, os.environ, "COSMOS_DIGIFAC")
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
            if not identity or str(identity[0]).casefold() != "digifac":
                raise RuntimeError("Configured PostgreSQL database is not DigiFac")
            connection_policy.check_role(cur, dsn, os.environ, "COSMOS_DIGIFAC")
            # Public manufacturing relations remain addressable. COSMOS-owned
            # objects are always schema-qualified and never added to search_path.
            cur.execute("SET search_path TO public, pg_catalog")
            timeout = os.environ.get("COSMOS_DIGIFAC_STATEMENT_TIMEOUT_MS", "30000")
            if not timeout.isdigit() or not 100 <= int(timeout) <= 600000:      # same range as digifac.factory
                raise ValueError("Invalid DigiFAC statement timeout")
            cur.execute("SET statement_timeout = %s", (int(timeout),))
        conn.commit()
        return conn
    except (DigiFacDatabaseNotConfigured, DigiFacConfigurationError):
        if conn is not None:
            conn.close()
        raise
    except Exception:
        if conn is not None:
            conn.close()
        # Driver messages may contain a credential-bearing DSN.
        raise RuntimeError("The DigiFAC PostgreSQL database is unavailable.") from None
