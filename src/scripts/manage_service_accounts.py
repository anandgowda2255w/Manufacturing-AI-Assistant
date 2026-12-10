"""Manage service-to-service accounts for the REST API.

    python scripts/manage_service_accounts.py create NAME          # prints the API key ONCE
    python scripts/manage_service_accounts.py deactivate SERVICE_ID | activate SERVICE_ID
    python scripts/manage_service_accounts.py list

MFGAI no longer stores service-to-machine grants. Service accounts authenticate only; manufacturing access remains
denied until the verified FactoryDB identity and permission adapter is configured. Keys are stored as hashes.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(argv=None) -> int:
    from backend import security
    from backend.database import get_connection
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("create").add_argument("name")
    for c in ("activate", "deactivate"):
        sub.add_parser(c).add_argument("service_id", type=int)
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "create":
        try:
            sid, key = security.create_service_account(a.name)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 1
        print(f"Service account {a.name!r} created with id {sid}.\nAPI key (shown ONCE, store it securely): {key}\n"
              "It cannot access manufacturing data until the verified FactoryDB authorization adapter is configured.")
    elif a.cmd in ("activate", "deactivate"):
        security.set_service_account_active(a.service_id, a.cmd == "activate")
        print(f"Service {a.service_id} {a.cmd}d.")
    else:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT service_id, name, active FROM mfgai_app.service_accounts ORDER BY 1")
                for sid, name, active in cur.fetchall():
                    print(f"{sid}\t{name}\t{'active' if active else 'inactive'}\tno FactoryDB scope")
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
