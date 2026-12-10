"""Ephemeral test doubles shaped like the supplied FactoryDB user records.

These objects model ``usermanager.userid/usertype/machineselected/
operatormachines``. They never create database rows or MFGAI assignments.
"""
from __future__ import annotations

import json
import uuid

from factory_data import audit


USERS = {}
SERVICES = {}
AUDIT_SINK = None
TEST_MACHINE_CATALOG = {f"_FACTORY00001D01M{n}" for n in ("13", "16", "18", "20", "21", "23", "24", "25", "27", "41")}


def reset():
    USERS.clear()
    SERVICES.clear()


def make_user(role="operator", machines=()):
    username = f"{role}_test_{uuid.uuid4().hex[:8]}"
    user_type = {"admin": 1, "manager": 2, "operator": 3}.get(role, 0)
    encoded = "".join(f"{str(machine)}&&" for machine in machines)
    user = {"user_id": username, "username": username, "role": role,
            "factory_data_user_type": user_type, "active": True, "fullname": "test double",
            "machineselected": encoded if user_type in {1, 2} else "",
            "operatormachines": encoded if user_type == 3 else "-"}
    USERS[username.casefold()] = user
    return dict(user)


def get_user_by_id(user_id):
    user = USERS.get(str(user_id).casefold())
    return dict(user) if user else None


def get_user_by_username(username):
    return get_user_by_id(username)


def get_grants(user_id):
    user = get_user_by_id(user_id)
    if not user:
        return set()
    if user["factory_data_user_type"] == 3:
        raw = user["operatormachines"] or ""
        return {part for part in raw.split("&&") if part} if "&&" in raw else set()
    if user["factory_data_user_type"] in {1, 2}:
        raw = user["machineselected"] or ""
        return {part for part in raw.split("&&") if part} if "&&" in raw else set(TEST_MACHINE_CATALOG)
    return set()


def grant_user_machine(user_id, machine_id):
    user = get_user_by_id(user_id)
    if not user:
        raise LookupError("Test identity is not registered.")
    field = "operatormachines" if user["factory_data_user_type"] == 3 else "machineselected"
    current = get_grants(user_id)
    current.add(str(machine_id))
    USERS[str(user_id).casefold()][field] = "".join(f"{mid}&&" for mid in sorted(current))


def revoke_user_machine(user_id, machine_id):
    user = get_user_by_id(user_id)
    if not user:
        return
    field = "operatormachines" if user["factory_data_user_type"] == 3 else "machineselected"
    current = get_grants(user_id)
    current.discard(str(machine_id))
    USERS[str(user_id).casefold()][field] = "".join(f"{mid}&&" for mid in sorted(current))


def replace_user_assignments(actor_id, target_user_id, machine_ids):
    raise RuntimeError("FactoryDB owns machine permissions; test code must use explicit FactoryDB-shaped fixtures.")


def principal_for_user_id(user_id):
    from backend.security import Principal
    user = get_user_by_id(user_id)
    if not user or not user["active"]:
        return None
    return Principal("user", user["user_id"], user["username"], user["role"])


def make_service(machines=()):
    if machines:
        raise ValueError("Service-account manufacturing assignments are not supported by the verified policy.")
    service_id = max((item["service_id"] for item in SERVICES.values()), default=0) + 1
    key = "test-service-" + uuid.uuid4().hex
    name = "service_test_" + uuid.uuid4().hex[:8]
    SERVICES[key] = {"service_id": service_id, "name": name, "active": True}
    return {"service_id": service_id, "key": key, "headers": {"X-API-Key": key}}


def service_principal(raw_key):
    from backend.security import Principal
    item = SERVICES.get(raw_key)
    if not item or not item["active"]:
        return None
    return Principal("service", item["service_id"], item["name"], "service")


class _MemoryAudit:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


def reset_audit():
    global AUDIT_SINK
    AUDIT_SINK = _MemoryAudit()
    audit.set_sinks(AUDIT_SINK)
    return AUDIT_SINK


def audit_rows(**where):
    """Legacy-shaped read helper backed only by this test's memory sink."""
    if AUDIT_SINK is None:
        return []
    out = []
    for event in AUDIT_SINK.events:
        details = dict(event.details)
        row = (None, event.timestamp, event.kind, event.outcome, event.actor,
               details.get("machine_id"), details.get("channel"), event.correlation_id,
               json.dumps(details, sort_keys=True))
        if all(getattr(event, key, details.get(key)) == value for key, value in where.items()):
            out.append(row)
    return out
