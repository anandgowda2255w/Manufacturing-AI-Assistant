"""Create the MFGAI aggregate store inside the factory database (approved option A, 2026-11-05).

* Applies database/migrations/001_mfgai_app_aggregates.sql (schema mfgai_app + 3 tables; idempotent).
* Creates the login role ``mfgai_aggregator`` that may write ONLY to mfgai_app (no rights on FactoryDB's
  public schema), with a generated password.
* Writes MFGAI_APP_DSN for that role into src/.env. The password is never printed.

Runs once with an administrative DSN (default: MFGAI_FACTORY_DSN from .env). FactoryDB's own tables are not
touched: every statement targets the mfgai_app schema or the new role.

    python scripts/dba/setup_mfgai_app.py
"""
import re
import secrets
import sys
from pathlib import Path

import psycopg2
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / ".env"
MIGRATION = ROOT / "database" / "migrations" / "001_mfgai_app_aggregates.sql"
ROLE = "mfgai_aggregator"


def main():
    env = dotenv_values(ENV)
    admin_dsn = env.get("MFGAI_FACTORY_DSN")
    if not admin_dsn:
        sys.exit("MFGAI_FACTORY_DSN is not set in .env")
    password = secrets.token_urlsafe(24)
    conn = psycopg2.connect(admin_dsn, connect_timeout=10)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        db = cur.fetchone()[0]
        if db.casefold() != "factory":
            sys.exit(f"Refusing: connected to {db!r}, expected the factory database")
        cur.execute(MIGRATION.read_text(encoding="utf-8"))
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,))
        if cur.fetchone():
            cur.execute(f"ALTER ROLE {ROLE} WITH LOGIN PASSWORD %s", (password,))
        else:
            cur.execute(f"CREATE ROLE {ROLE} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %s",
                        (password,))
        cur.execute(f'GRANT CONNECT ON DATABASE "{db}" TO {ROLE}')
        cur.execute(f"GRANT USAGE ON SCHEMA mfgai_app TO {ROLE}")
        cur.execute(f"GRANT SELECT, INSERT, UPDATE ON mfgai_app.agg_view_day, mfgai_app.agg_shift_production, "
                    f"mfgai_app.agg_job_run TO {ROLE}")
        cur.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA mfgai_app TO {ROLE}")
        cur.execute(f"REVOKE ALL ON SCHEMA public FROM {ROLE}")
        cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'mfgai_app'")
        tables = cur.fetchone()[0]
    conn.close()

    host = re.search(r"\bhost=(\S+)", admin_dsn).group(1)
    port = (re.search(r"\bport=(\S+)", admin_dsn) or [None, "5432"])[1]
    app_dsn = f"host={host} port={port} dbname={db} user={ROLE} password={password}"
    text = ENV.read_text(encoding="utf-8")
    line = f"MFGAI_APP_DSN={app_dsn}"
    if re.search(r"(?m)^MFGAI_APP_DSN=.*$", text):
        text = re.sub(r"(?m)^MFGAI_APP_DSN=.*$", lambda _m: line, text)
    else:
        text = text.rstrip("\n") + "\n# MFGAI aggregate store (mfgai_app schema in factory, role mfgai_aggregator)\n" \
               + line + "\nMFGAI_AGGREGATES=on\n"
    ENV.write_text(text, encoding="utf-8")
    print(f"mfgai_app ready in {db}: {tables} tables; role {ROLE} created/updated; MFGAI_APP_DSN written to .env")


if __name__ == "__main__":
    main()
