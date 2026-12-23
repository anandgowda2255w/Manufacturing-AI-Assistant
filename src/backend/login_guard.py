"""Login brute-force protection and audited credential checks shared by Streamlit and REST.

Sign-in attempts are limited in front of ``backend.auth.authenticate_user``:

* ``MFGAI_LOGIN_MAX_FAILURES`` failed attempts (default 5) for the same user id within
  ``MFGAI_LOGIN_WINDOW_SECONDS`` (default 900) lock that user id for
  ``MFGAI_LOGIN_LOCKOUT_SECONDS`` (default 900). When a client address is known, a
  higher limit (``MFGAI_LOGIN_MAX_CLIENT_FAILURES``, default 50) applies per address, so one client cannot spray
  many user ids, while people sharing one office or proxy address do not lock each other out.
* A locked attempt is refused before the password is checked, so it cannot be used to probe
  passwords; the response is the same whether or not the user id exists.
* A successful login clears the user id's failure history.

State is in-memory per process (free, no extra infrastructure). A restart clears it; run behind a
single worker or accept per-worker limits.
"""
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, Optional

from backend import auth, security


class LoginLocked(Exception):
    """Too many failed attempts; ``retry_after`` is the remaining lockout in seconds."""

    def __init__(self, retry_after: int):
        super().__init__("Too many failed sign-in attempts. Try again later.")
        self.retry_after = max(1, int(retry_after))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return min(max(value, lo), hi)


class LoginThrottle:
    MAX_TRACKED = 10_000                    # user ids come from the caller, so memory needs a ceiling

    def __init__(self, max_failures: int, window_seconds: int, lockout_seconds: int,
                 clock: Callable[[], float] = time.monotonic, max_client_failures: Optional[int] = None):
        self.max_failures = max_failures
        self.max_client_failures = max_client_failures or max_failures
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: Dict[str, Deque[float]] = {}
        self._locked_until: Dict[str, float] = {}

    @classmethod
    def from_env(cls) -> "LoginThrottle":
        return cls(_env_int("MFGAI_LOGIN_MAX_FAILURES", 5, 1, 100),
                   _env_int("MFGAI_LOGIN_WINDOW_SECONDS", 900, 60, 86400),
                   _env_int("MFGAI_LOGIN_LOCKOUT_SECONDS", 900, 60, 86400),
                   max_client_failures=_env_int("MFGAI_LOGIN_MAX_CLIENT_FAILURES", 50, 1, 10_000))

    def _remaining(self, key: str, now: float) -> float:
        until = self._locked_until.get(key)
        if until is None:
            return 0.0
        if until <= now:
            self._locked_until.pop(key, None)
            self._failures.pop(key, None)
            return 0.0
        return until - now

    def check(self, *keys: str) -> None:
        now = self._clock()
        with self._lock:
            remaining = max((self._remaining(k, now) for k in keys if k), default=0.0)
        if remaining > 0:
            raise LoginLocked(int(remaining) + 1)

    def _purge(self, now: float) -> None:
        """Drop finished lockouts and old failures; past the ceiling, also the oldest unlocked entries."""
        for key in [k for k, until in self._locked_until.items() if until <= now]:
            del self._locked_until[key]
        for key in [k for k, h in self._failures.items() if not h or now - h[-1] > self.window_seconds]:
            del self._failures[key]
        for key in sorted(self._failures, key=lambda k: self._failures[k][-1])[:-self.MAX_TRACKED // 2]:
            del self._failures[key]

    def record_failure(self, *keys: str) -> None:
        now = self._clock()
        with self._lock:
            if len(self._failures) + len(self._locked_until) >= self.MAX_TRACKED:
                self._purge(now)
            for key in (k for k in keys if k):
                history = self._failures.setdefault(key, deque())
                history.append(now)
                while history and now - history[0] > self.window_seconds:
                    history.popleft()
                limit = self.max_client_failures if key.startswith("client:") else self.max_failures
                if len(history) >= limit:
                    self._locked_until[key] = now + self.lockout_seconds
                    history.clear()

    def record_success(self, user_key: str) -> None:
        with self._lock:
            self._failures.pop(user_key, None)
            self._locked_until.pop(user_key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._locked_until.clear()


throttle = LoginThrottle.from_env()


def _keys(username: str, client: Optional[str]):
    user_key = "user:" + (username or "").strip().casefold()
    client_key = ("client:" + client.strip()) if client and client.strip() else None
    return user_key, client_key


def login(username: str, password: str, *, channel: str, client: Optional[str] = None,
          correlation_id: Optional[str] = None):
    """Throttled, audited FactoryDB credential check.

    Returns the user dict, or ``None`` for invalid credentials. Raises ``LoginLocked`` while locked
    and ``auth.AuthenticationProviderUnavailable`` (including ``PasswordKeyNotConfigured``) when the
    credential source cannot be used. Passwords are never logged.
    """
    name = (username or "").strip()[:64]
    user_key, client_key = _keys(name, client)
    cid = correlation_id or security.current_correlation_id()
    try:
        throttle.check(user_key, client_key)
    except LoginLocked:
        security.audit_access("unknown", None, "denied", channel, kind="authentication", reason="locked_out",
                              correlation_id=cid, username=name)
        raise
    try:
        user = auth.authenticate_user(name, password)
    except auth.AuthenticationProviderUnavailable as exc:
        reason = "password_key_not_configured" if isinstance(exc, auth.PasswordKeyNotConfigured) else "provider_unavailable"
        security.audit_access("unknown", None, "denied", channel, kind="authentication", reason=reason,
                              correlation_id=cid, username=name)
        raise
    if user is None:
        throttle.record_failure(user_key, client_key)
        security.audit_access("unknown", None, "denied", channel, kind="authentication", reason="invalid_login",
                              correlation_id=cid, username=name)
        return None
    throttle.record_success(user_key)
    security.audit_access(f"user:{user['user_id']} ({user['username']})", None, "allowed", channel,
                          kind="authentication", reason="login", correlation_id=cid)
    return user
