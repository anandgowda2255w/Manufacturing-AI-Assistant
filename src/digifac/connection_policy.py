"""Connection policy shared by every COSMOS PostgreSQL connection (DigiFAC reader, COSMOS app/aggregates).

The database location is configuration only: the DSN (``COSMOS_DIGIFAC_DSN`` / ``COSMOS_APP_DSN``) names the host,
port, database and role, so the same code runs against a local test database or the DigiFAC server on another
machine. This module adds the rules that make a remote connection safe, all driven by the environment:

==================================  ===============================================================================
<PREFIX>_CONNECT_TIMEOUT            seconds to wait for the server (default 5, allowed 1-120)
<PREFIX>_SSLMODE                    libpq sslmode (disable|allow|prefer|require|verify-ca|verify-full); overrides
                                    an sslmode inside the DSN. Not set = the DSN's value (libpq default: prefer).
<PREFIX>_SSLROOTCERT                CA certificate file for verify-ca / verify-full
COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE  ``true`` permits a non-TLS connection to a REMOTE host (only for a private
                                    network/VPN that already encrypts traffic). Default: refused.
==================================  ===============================================================================

``<PREFIX>`` is ``COSMOS_DIGIFAC`` or ``COSMOS_APP``.

* A remote host (anything but localhost / 127.0.0.1 / ::1 / a Unix socket) requires sslmode require, verify-ca or
  verify-full unless explicitly allowed above. Nothing falls back to a local database.
* A PostgreSQL superuser is refused. The only exception is development (``COSMOS_ENV=development``) on a loopback host,
  or on a literal private-LAN IP when ``COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT=true`` is also set; a warning is
  logged instead.

Every failure is a :class:`SourceInvalidConfiguration` whose fixed message names the setting to change and never
contains the host, user, password or database name.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any, Dict, Mapping, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .errors import SourceInvalidConfiguration

log = logging.getLogger(__name__)

SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
ENCRYPTED_SSL_MODES = ("require", "verify-ca", "verify-full")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_KV_RE = re.compile(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|\S+)")
_superuser_warned: set = set()   # prefixes already warned about (development superuser allowance)


def dsn_parts(dsn: str) -> Dict[str, str]:
    """The keys of a libpq key/value string or a postgresql:// URI (no driver needed; values are not logged)."""
    dsn = (dsn or "").strip()
    if dsn.startswith(("postgresql://", "postgres://")):
        u = urlparse(dsn)
        out = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if u.hostname:
            out.setdefault("host", unquote(u.hostname))
        if u.port:
            out.setdefault("port", str(u.port))
        if u.path and u.path != "/":
            out.setdefault("dbname", unquote(u.path.lstrip("/")))
        if u.username:
            out.setdefault("user", unquote(u.username))
        return out
    return {k: v.strip("'") for k, v in _KV_RE.findall(dsn)}


def is_loopback(host: Optional[str]) -> bool:
    """True when every host in the DSN is this machine (no host = libpq's local default)."""
    if not host:
        return True
    return all(h.strip().lower() in _LOOPBACK or h.strip().startswith("/") for h in host.split(","))


def _timeout(env: Mapping[str, str], name: str) -> int:
    raw = env.get(name)
    if raw in (None, ""):
        return 5
    try:
        v = int(raw)
    except ValueError:
        raise SourceInvalidConfiguration(f"{name} must be a whole number.") from None
    if not 1 <= v <= 120:
        raise SourceInvalidConfiguration(f"{name} must be between 1 and 120.")
    return v


def connect_kwargs(env: Mapping[str, str], prefix: str) -> Dict[str, Any]:
    """Keyword arguments for ``psycopg2.connect`` (they override the same keys inside the DSN)."""
    kw: Dict[str, Any] = {"connect_timeout": _timeout(env, f"{prefix}_CONNECT_TIMEOUT")}
    mode = (env.get(f"{prefix}_SSLMODE") or "").strip().lower()
    if mode:
        if mode not in SSL_MODES:
            raise SourceInvalidConfiguration(f"{prefix}_SSLMODE must be one of: {', '.join(SSL_MODES)}.")
        kw["sslmode"] = mode
    root = (env.get(f"{prefix}_SSLROOTCERT") or "").strip()
    if root:
        kw["sslrootcert"] = root
    return kw


def check_transport(dsn: str, env: Mapping[str, str], prefix: str) -> None:
    """Refuse an unencrypted connection to another machine unless it was explicitly allowed."""
    parts = dsn_parts(dsn)
    if is_loopback(parts.get("host") or parts.get("hostaddr")):
        return
    mode = (env.get(f"{prefix}_SSLMODE") or parts.get("sslmode") or "prefer").strip().lower()
    if mode in ENCRYPTED_SSL_MODES:
        return
    if (env.get("COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE") or "").strip().lower() == "true":
        return
    raise SourceInvalidConfiguration(
        f"{prefix}_DSN points to a remote PostgreSQL server without TLS. Set {prefix}_SSLMODE=require "
        "(or verify-ca / verify-full), or COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE=true for an encrypted private network/VPN.")


def is_private_lan(host: Optional[str]) -> bool:
    """True when every host in the DSN is a literal private-network IP (10/8, 172.16/12, 192.168/16, fc00::/7).
    Host names are not resolved and do not count: their address cannot be verified here."""
    if not host:
        return False
    try:
        return all(ipaddress.ip_address(h.strip()).is_private and not ipaddress.ip_address(h.strip()).is_loopback
                   for h in host.split(","))
    except ValueError:
        return False


def check_role(cursor, dsn: str, env: Mapping[str, str], prefix: str) -> None:
    """Refuse a superuser role. Development only warns: on a loopback host, or on a private-LAN IP when
    ``COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT=true`` is set explicitly."""
    cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    row = cursor.fetchone()
    if not row or row[0] is not True:
        return
    dev = (env.get("COSMOS_ENV") or "").strip().casefold() == "development"
    parts = dsn_parts(dsn)
    host = parts.get("host") or parts.get("hostaddr")
    lan_override = (env.get("COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT") or "").strip().lower() == "true"
    if dev and (is_loopback(host) or (lan_override and is_private_lan(host))):
        # Every new connection runs this check; warn once per process and prefix, not on every query.
        if prefix not in _superuser_warned:
            _superuser_warned.add(prefix)
            log.warning("%s_DSN uses a PostgreSQL superuser. Allowed only for local development; use a restricted "
                        "role. (Shown once per process.)", prefix)
        return
    raise SourceInvalidConfiguration(
        f"{prefix}_DSN uses a PostgreSQL superuser. Configure the restricted COSMOS role for this connection.")
