"""Ephemeral FactoryDB-shaped identity helpers for route/chatbot security tests.

These doubles model source user types and machine-selection strings. They
write no database rows or audit records.
"""
from tests.support import test_identities

PASSWORD = "Mocked-FactoryDB-credential"


def unique(prefix: str) -> str:
    import uuid
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def make_user(role="operator", machines=()):
    return test_identities.make_user(role, machines)


def user_headers(user, now=None):
    from backend import security
    token, _ = security.issue_user_token(user["user_id"], now=now)
    return {"Authorization": f"Bearer {token}"}


def make_service(machines=()):
    return test_identities.make_service(machines)


def audit_rows(**where):
    """Read only the per-test memory sink; there is no durable audit table."""
    return test_identities.audit_rows(**where)
