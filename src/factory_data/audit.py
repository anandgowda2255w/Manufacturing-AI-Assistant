"""Audit trail shared by configuration and security events.

Every event has: kind, outcome, actor (who), correlation id, UTC timestamp and a small details dict. Secrets are
never recorded: keys that look like credentials are removed and long values are truncated.
The application writes events to a file (``FileAuditSink``, installed by ``backend.security``). Tests may inject an
in-memory sink when an assertion needs to inspect an event.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

_SECRET_HINTS = ("password", "passwd", "secret", "token", "api_key", "apikey", "authorization", "dsn", "credential")
_logger = logging.getLogger("mfgai.audit")


@dataclass(frozen=True)
class AuditEvent:
    kind: str                      # e.g. "config_change", "machine_access"
    outcome: str                   # e.g. "applied", "rejected", "allowed", "denied"
    actor: str
    details: Dict[str, Any] = field(default_factory=dict)
    correlation_id: str = ""
    timestamp: str = ""


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None: ...


def scrub(details: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in (details or {}).items():
        if any(h in str(k).lower() for h in _SECRET_HINTS):
            continue
        out[str(k)] = v if isinstance(v, (int, float, bool, type(None))) else str(v)[:200]
    return out


class LoggingAuditSink:
    def record(self, event: AuditEvent) -> None:
        _logger.info(json.dumps(asdict(event), sort_keys=True, default=str))


class FileAuditSink:
    """Appends one JSON line per event to ``audit-YYYY-MM-DD.jsonl`` (UTC day). The application never edits or
    deletes these files: retention and backup belong to whoever runs the server."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        probe = self.folder / f".write-test-{os.getpid()}"
        probe.touch()                       # an unwritable folder fails at start-up, not at the first event
        probe.unlink()
        self._write_lock = threading.Lock()

    def record(self, event: AuditEvent) -> None:
        line = json.dumps(asdict(event), sort_keys=True, default=str, ensure_ascii=False) + "\n"
        path = self.folder / f"audit-{(event.timestamp or datetime.now(timezone.utc).isoformat())[:10]}.jsonl"
        with self._write_lock:
            # one unbuffered append per event, readable by the server's own account only (POSIX)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)


class MemoryAuditSink:
    """Collects events (used by tests and as a building block)."""

    def __init__(self):
        self.events: List[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.events.append(event)


_lock = threading.Lock()
# Filled by backend.security.install_audit_sinks(). Tests may inject a MemoryAuditSink for assertions.
_sinks: List[AuditSink] = []


def set_sinks(*sinks: AuditSink) -> None:
    """Replace the active sinks (the logging sink is kept unless omitted)."""
    global _sinks
    with _lock:
        _sinks = list(sinks)


def get_sinks() -> List[AuditSink]:
    return list(_sinks)


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def record(kind: str, outcome: str, actor: str, correlation_id: Optional[str] = None, **details) -> AuditEvent:
    ev = AuditEvent(kind, outcome, actor or "unknown", scrub(details), correlation_id or new_correlation_id(),
                    datetime.now(timezone.utc).isoformat())
    for sink in get_sinks():
        try:
            sink.record(ev)
        except Exception:                       # auditing must never break a request, but is never silent
            _logger.exception("audit sink failed")
    return ev
