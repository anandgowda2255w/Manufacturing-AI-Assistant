"""Connection diagnostics for the FactoryDB PostgreSQL database (run on the chatbot machine).

    python -m factory_data.diagnose

Prints one line per check (OK / WARN / FAIL / SKIPPED) with a category and a hint. It never prints the
connection string, user name, password or database name; the host and port are shown because they are
needed to diagnose a remote connection. Exit status 0 = no FAIL.
"""
from __future__ import annotations

import os
import sys
from typing import Dict, List, Mapping, Optional

from .errors import FactoryDataSourceError, classify
import logging

_log = logging.getLogger(__name__)

REQUIRED_TABLES = (
    "devicesettings", "machinerealtime", "machinerealtimehistory", "shiftsettings", "downtimesettings",
    "alarmsettings", "rejectioncountdb", "rejection", "productioninfile", "productionoutfile",
    "workcentre", "mqttserversettings", "devicerawdatasettings", "othersettings", "scriptsettings",
    "groupsettings", "categorysettings", "inchargesettings", "machinebrandsettings")

HINTS = {
    "SERVER_UNREACHABLE": "Check the server LAN IP/host name, that PostgreSQL listens on it "
                          "(listen_addresses), and that the firewall allows the PostgreSQL port.",
    "TIMEOUT": "The host did not answer within MFGAI_FACTORY_CONNECT_TIMEOUT; check the network/firewall.",
    "AUTHENTICATION_FAILED": "Check the user name and password of the dedicated read-only account.",
    "HOST_NOT_ALLOWED": "Add a pg_hba.conf rule for this machine's IP (restricted to the dedicated "
                        "read-only user and database) and reload PostgreSQL.",
    "DATABASE_NOT_FOUND": "Check the database name in the connection string.",
    "PERMISSION_DENIED": "Grant SELECT on the listed tables/views to the read-only account.",
    "SCHEMA_MISMATCH": "This does not look like a FactoryDB database (or a different version).",
}


def _row(check: str, status: str, detail: str = "", hint: str = "") -> Dict[str, str]:
    return {"check": check, "status": status, "detail": detail, "hint": hint}


def diagnose(env: Optional[Mapping[str, str]] = None, connect=None) -> List[Dict[str, str]]:
    env = os.environ if env is None else env
    out: List[Dict[str, str]] = []
    dsn = env.get("MFGAI_FACTORY_DSN")
    if not dsn:
        return [_row("configuration", "FAIL", "MFGAI_FACTORY_DSN is not set",
                     "Copy .env.example and fill in the FactoryDB PostgreSQL connection settings.")]
    try:
        from psycopg2.extensions import parse_dsn
        parts = parse_dsn(dsn)
    except Exception:
        return [_row("configuration", "FAIL", "MFGAI_FACTORY_DSN is not a valid connection string")]
    host, port = parts.get("host", "(none)"), parts.get("port", "5432")
    loop = host in ("localhost", "127.0.0.1", "::1")
    out.append(_row("configuration", "WARN" if loop else "OK", f"host={host} port={port}",
                    "Loopback is only correct if PostgreSQL runs on THIS machine." if loop else ""))
    try:
        from .factory import _connector
        conn = (connect or _connector(env))()
    except FactoryDataSourceError as exc:
        out.append(_row("connection", "FAIL", exc.category + ": " + exc.public_message,
                        HINTS.get(exc.category, "")))
        return out
    out.append(_row("connection", "OK", "connected (read-only session, timeouts applied)"))
    try:
        def q(sql, params=()):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()
        out.append(_row("server", "OK", "PostgreSQL " + str(q("SHOW server_version")[0][0])))
        missing, denied = [], []
        for t in REQUIRED_TABLES:
            ex = q("SELECT to_regclass(%s)", (t,))[0][0]
            if ex is None:
                missing.append(t)
            elif not q("SELECT has_table_privilege(current_user, %s, 'SELECT')", (t,))[0][0]:
                denied.append(t)
        out.append(_row("required tables", "FAIL" if missing else "OK",
                        ("missing: " + ", ".join(missing)) if missing else f"{len(REQUIRED_TABLES)} present",
                        HINTS["SCHEMA_MISMATCH"] if missing else ""))
        out.append(_row("select privilege", "FAIL" if denied else "OK",
                        ("denied on: " + ", ".join(denied)) if denied else "SELECT granted",
                        HINTS["PERMISSION_DENIED"] if denied else ""))
        writable = [t for t in REQUIRED_TABLES if q("SELECT to_regclass(%s)", (t,))[0][0] is not None and
                    q("SELECT has_table_privilege(current_user, %s, 'INSERT,UPDATE,DELETE')", (t,))[0][0]]
        out.append(_row("account is read-only", "WARN" if writable else "OK",
                        ("write privilege on: " + ", ".join(writable)) if writable else "no write privilege",
                        "Use a dedicated account with SELECT only." if writable else ""))
        ext = [r[0] for r in q("SELECT extname FROM pg_extension")]
        out.append(_row("timescaledb extension", "OK" if "timescaledb" in ext else "WARN",
                        "present" if "timescaledb" in ext else "not installed in this database",
                        "FactoryDB creates its daily views with time_bucket (TimescaleDB); already-created "
                        "views can still be read."))
        n = q("SELECT count(*) FROM pg_matviews WHERE matviewname ~ '_[0-9]{8}$'")[0][0]
        out.append(_row("daily report views", "OK" if n else "WARN", f"{n} found",
                        "" if n else "Without daily views FactoryDB production/OEE history cannot be calculated."))
        if n:
            readable, first, last, schemas = q(
                "SELECT count(*) FILTER (WHERE to_regclass(quote_ident(matviewname)) IS NOT NULL), "
                "min(substring(matviewname from '[0-9]{8}$')), max(substring(matviewname from '[0-9]{8}$')), "
                "string_agg(DISTINCT schemaname, ', ') FROM pg_matviews WHERE matviewname ~ '_[0-9]{8}$'")[0]
            out.append(_row("daily views readable", "OK" if readable == n else "WARN",
                            f"{readable} of {n} resolve on this connection's search_path; dates {first}..{last}; "
                            f"schemas: {schemas}",
                            "" if readable == n else "Some daily views exist in a schema outside the search_path; "
                            "MFGAI reports them as DAILY_VIEW_SCHEMA_MISMATCH and does not read them."))
        try:
            vals = q("SELECT (SELECT frequencyinseconds FROM mqttserversettings LIMIT 1), "
                     "(SELECT maxdiffpartcount FROM othersettings LIMIT 1), "
                     "(SELECT oeeperfcalc FROM scriptsettings LIMIT 1), "
                     "(SELECT defaultmsginseconds FROM scriptsettings LIMIT 1)")[0]
            names = ("frequencyinseconds", "maxdiffpartcount", "oeeperfcalc", "defaultmsginseconds")
            out.append(_row("calculation settings", "OK" if vals[0] and vals[1] else "FAIL",
                            ", ".join(f"{n}={v}" for n, v in zip(names, vals))))
        except Exception as exc:
            out.append(_row("calculation settings", "FAIL", classify(exc).category))
    except Exception as exc:
        e = classify(exc)
        out.append(_row("diagnostics", "FAIL", e.category + ": " + e.public_message, HINTS.get(e.category, "")))
    finally:
        try:
            conn.close()
        except Exception:
            _log.debug("Closing a database connection failed", exc_info=True)
    return out


def main() -> int:
    rows = diagnose()
    for r in rows:
        print(f"[{r['status']:4}] {r['check']}: {r['detail']}" + (f"\n        hint: {r['hint']}" if r["hint"] else ""))
    return 1 if any(r["status"] == "FAIL" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
