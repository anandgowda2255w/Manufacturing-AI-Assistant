"""Read existing FactoryDB user-type and machine-selection data for authorization.

Mirrors ``Utility.GetUserIDStringQuery`` in the supplied FactoryDB source:
operators (type 3) get their ``&&``-delimited ``operatormachines`` list or nothing;
admins/supervisors (types 1/2) get their ``&&``-delimited ``machineselected`` list,
or every ``devicesettings`` machine when that list is blank/undelimited (FactoryDB's
own fallback, adopted 2026-11-11). Other user types get nothing. The query is
uncached so permission changes apply on the next request.
"""
from typing import Callable, Optional
import os

from backend.database import get_connection
import logging

_log = logging.getLogger(__name__)

_permission_provider: Optional[Callable[[str], set]] = None


def configure_permission_provider_for_testing(provider: Optional[Callable[[str], set]]) -> None:
    """Inject an isolated provider in unit tests; this does not configure production access."""
    global _permission_provider
    _permission_provider = provider


def get_authorized_machine_ids(user_id):
    if user_id is None:
        return set()

    # Explicit local-only bypass for feature testing. Both flags are required;
    # never enable this mode in production. PostgreSQL must still be reachable.
    if (
        os.environ.get("MFGAI_AUTH_MODE", "").strip().casefold() == "development"
        and os.environ.get("MFGAI_ENV", "").strip().casefold() == "development"
    ):
        conn = None
        try:
            conn = get_connection()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT machineid FROM public.devicesettings "
                    "WHERE enable1 = true ORDER BY machineid"
                )
                return {str(row[0]) for row in cur.fetchall() if row and row[0]}
        except Exception:
            return set()
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    _log.debug("Closing a database connection failed", exc_info=True)
    if _permission_provider is not None:
        try:
            return {str(mid) for mid in _permission_provider(str(user_id)) if mid}
        except Exception:
            return set()
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT usertype, operatormachines, machineselected "
                        "FROM public.usermanager WHERE LOWER(userid)=LOWER(%s)", (str(user_id),))
            user = cur.fetchone()
            if not user:
                return set()
            user_type, operator_machines, selected_machines = user
            if user_type == 3:
                # FactoryDB source only yields operator machines when its stored
                # delimiter is present; do not guess a single-item encoding.
                raw = operator_machines or ""
                if "&&" not in raw:
                    return set()
                return {part.strip() for part in raw.split("&&") if part.strip()}
            if user_type not in {1, 2}:
                return set()
            raw = selected_machines or ""
            if "&&" not in raw:
                # Matches FactoryDB Utility.GetUserIDStringQuery: an admin or supervisor
                # whose machineselected has no "&&" list (blank or undelimited) sees
                # every devicesettings machine.
                cur.execute("SELECT machineid FROM public.devicesettings ORDER BY machineid")
                return {str(row[0]) for row in cur.fetchall() if row and row[0]}
            return {part.strip() for part in raw.split("&&") if part.strip()}
    except Exception:
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                _log.debug("Closing a database connection failed", exc_info=True)


def get_user_machine_assignments(user_id):
    """Compatibility name for a read-only FactoryDB machine-scope lookup."""
    return get_authorized_machine_ids(user_id)


def is_machine_authorized(user_id, machine_id) -> bool:
    return bool(user_id is not None and machine_id and str(machine_id) in get_authorized_machine_ids(user_id))


def get_authorized_machines(user_id, all_machines):
    authorized_ids = get_authorized_machine_ids(user_id)
    return [m for m in all_machines if str(m.get("machine_id", "")) in authorized_ids]


def replace_user_machine_assignments(actor_id, target_user_id, machine_ids):
    raise RuntimeError("Machine permissions are managed by FactoryDB; MFGAI does not duplicate or edit them.")


def grant_machine_access(actor_id, target_user_id, machine_id):
    raise RuntimeError("Machine permissions are managed by FactoryDB.")


def revoke_machine_access(actor_id, target_user_id, machine_id):
    raise RuntimeError("Machine permissions are managed by FactoryDB.")
