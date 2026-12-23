"""Streamlit login and user administration for the web chatbot."""
from datetime import datetime, timezone
import hashlib
import os
import secrets
import uuid

from dotenv import load_dotenv
import streamlit as st
from dashboard.presentation import brand, page_heading

# Load local development settings even when the login module is imported first.
# Existing process environment variables take precedence over values in .env.
load_dotenv()

from backend.auth import AuthenticationProviderUnavailable, PasswordKeyNotConfigured, get_user_by_id, get_user_by_username
from backend import login_guard
from backend.login_guard import LoginLocked, login


def _env_seconds(name: str, default: int, unit: int, lo: int, hi: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return min(max(value, lo), hi) * unit


# Idle timeout (FactoryDB's own UI default SessionTime is 30 min; MFGAI defaults to 15) and an
# absolute limit after which the user must sign in again even while active.
SESSION_IDLE_SECONDS = _env_seconds("MFGAI_SESSION_IDLE_MINUTES", 15, 60, 1, 240)
SESSION_MAX_SECONDS = _env_seconds("MFGAI_SESSION_MAX_HOURS", 12, 3600, 1, 24)
_SERVER_INSTANCE_ID = uuid.uuid4().hex
_USER_SCOPED_SESSION_KEYS = (
    "messages", "pending_state", "recent_analyses", "session_machine", "session_date_range",
    "session_last_analysis", "param_start_date", "param_end_date", "show_custom_dates",
    "is_processing", "stop_requested", "pending_run", "queued_query", "active_view", "last_activity", "server_instance",
    "login_at",
)


def _idle_minutes() -> int:
    return SESSION_IDLE_SECONDS // 60


def _client_address():
    try:
        return getattr(st.context, "ip_address", None)
    except Exception:
        return None


def _clear_user_scoped_state():
    for key in _USER_SCOPED_SESSION_KEYS:
        st.session_state.pop(key, None)


def current_user():
    return st.session_state.get("user")


# A page reload (F5) starts a new Streamlit session. The signed-in tab keeps a random key in its page address
# (?s=...), and this server process keeps that tab's sign-in and conversation under the key, so a reload brings
# both back. Only in this process's memory: nothing is written to a database, a server restart signs everyone out,
# and the same idle / maximum session limits apply. Signing out removes the key. The key alone is not enough: it works
# only from the browser and address that signed in, so a copied link or a logged address does not open the session.
_SESSION_PARAM = "s"
SIGN_IN_COVER_FLAG = "_cover_first_page"           # set at sign-in, used once by dashboard/app.py
SESSION_EXPIRED_NOTE_KEY = "session_expired_note"
_NOT_RESTORED = ("is_processing", "stop_requested", "pending_run", "queued_query")


@st.cache_resource(show_spinner=False)
def _session_store():
    return {}


def _browser():
    """What a reload of the same tab has in common with the sign-in. None outside a real browser (tests)."""
    try:
        agent = st.context.headers.get("User-Agent") or ""
        forwarded = (st.context.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    except Exception:
        return None
    address = _client_address()
    text = "\n".join((agent, forwarded, address if isinstance(address, str) else ""))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _purge_sessions(store):
    """Forget sign-ins past the idle or maximum limit; nobody can restore them any more."""
    now = datetime.now(timezone.utc).timestamp()
    for key, entry in list(store.items()):
        if (now - entry.get("last_activity", 0) >= SESSION_IDLE_SECONDS
                or now - entry.get("login_at", 0) >= SESSION_MAX_SECONDS):
            store.pop(key, None)


def _page_key():
    try:
        return st.query_params.get(_SESSION_PARAM)
    except Exception:
        return None


def remember_session():
    """Keep this tab's sign-in and conversation under its page-address key (called on every run)."""
    user = st.session_state.get("user")
    if not user or user.get("_development_auth"):
        return
    key = st.session_state.get("_session_key")
    if not key:
        key = secrets.token_urlsafe(32)
        st.session_state["_session_key"] = key
    try:
        if st.query_params.get(_SESSION_PARAM) != key:
            st.query_params[_SESSION_PARAM] = key
    except Exception:
        pass
    snapshot = {"user": user}
    for name in _USER_SCOPED_SESSION_KEYS:
        if name in st.session_state and name not in _NOT_RESTORED:
            value = st.session_state[name]
            snapshot[name] = list(value) if isinstance(value, list) else value
    snapshot["_browser"] = _browser()
    store = _session_store()
    _purge_sessions(store)
    store[key] = snapshot


def _restore_session():
    """After a reload: the sign-in and conversation kept under the page-address key, if any."""
    key = _page_key()
    entry = _session_store().get(key) if key else None
    if not entry or entry.get("_browser") != _browser():
        return False
    for name, value in entry.items():
        if name == "_browser":
            continue
        st.session_state[name] = list(value) if isinstance(value, list) else value
    st.session_state["_session_key"] = key
    return True


def _forget_session():
    key = st.session_state.pop("_session_key", None) or _page_key()
    if key:
        _session_store().pop(key, None)
    try:
        st.query_params.pop(_SESSION_PARAM, None)
    except Exception:
        pass


def _login_user(user):
    st.session_state["user"] = user
    st.session_state["server_instance"] = _SERVER_INSTANCE_ID
    now = datetime.now(timezone.utc).timestamp()
    st.session_state["last_activity"] = now
    st.session_state["login_at"] = now
    _clear_user_scoped_state_except_identity()
    # the first page after sign-in is drawn under a cover and shown in one piece (dashboard/app.py)
    st.session_state[SIGN_IN_COVER_FLAG] = True


def _clear_user_scoped_state_except_identity():
    # A successful login always starts with a fresh, transient conversation.
    for key in _USER_SCOPED_SESSION_KEYS:
        if key not in ("server_instance", "last_activity", "login_at"):
            st.session_state.pop(key, None)
    st.session_state["messages"] = []
    st.session_state["pending_state"] = None
    st.session_state.pop("_session_key", None)       # a new sign-in gets a new page-address key
    remember_session()


def require_login():
    """Require FactoryDB login, except for an explicitly configured local dev identity.

    Development mode bypasses only password entry in the Streamlit UI. It still
    resolves a real FactoryDB account and retains its existing role/machine scope.
    REST API authentication is not affected by this setting.
    """
    auth_mode = os.environ.get("MFGAI_AUTH_MODE", "factory").strip().casefold()
    app_env = os.environ.get("MFGAI_ENV", "").strip().casefold()

    if auth_mode == "development":
        # Explicit local-only bypass: do not query FactoryDB user records here.
        # Manufacturing data still requires a working FactoryDB PostgreSQL connection.
        if app_env != "development":
            st.error(
                "Development authentication bypass is disabled: set "
                "MFGAI_ENV=development and MFGAI_AUTH_MODE=development only "
                "in an isolated development environment."
            )
            st.stop()

        dev_username = os.environ.get("MFGAI_DEV_USERNAME", "mfgai-dev").strip()
        if not dev_username:
            dev_username = "mfgai-dev"

        # Synthetic identity only. This is NOT a verified FactoryDB account.
        # The authorization module has a matching development-only machine-scope
        # path, gated by the same two explicit environment flags.
        return {
            "user_id": dev_username,
            "username": dev_username,
            "fullname": "Local Development User",
            "role": "admin",
            "factory_data_user_type": None,
            "active": True,
            "_development_auth": True,
        }

    if auth_mode != "factory":
        st.error("Invalid MFGAI_AUTH_MODE. Use 'factory' or the explicitly configured local 'development' mode.")
        st.stop()

    if not st.session_state.get("user"):
        _restore_session()                           # page reload (F5): same tab, same sign-in and conversation
    user = st.session_state.get("user")
    now = datetime.now(timezone.utc).timestamp()
    if user:
        last = st.session_state.get("last_activity", 0)
        login_at = st.session_state.get("login_at", 0)
        same_process = st.session_state.get("server_instance") == _SERVER_INSTANCE_ID
        if same_process and now - last < SESSION_IDLE_SECONDS and now - login_at < SESSION_MAX_SECONDS:
            fresh = get_user_by_id(user["user_id"])
            if fresh and fresh.get("active"):
                st.session_state["user"] = fresh
                st.session_state["last_activity"] = now
                remember_session()
                return fresh
        _forget_session()
        _clear_user_scoped_state()
        st.session_state.pop("user", None)
        with st.container(key=SESSION_EXPIRED_NOTE_KEY):    # hidden by CSS after 10 s (dashboard/styles.py)
            st.warning("Your session expired. Please sign in again.")
    _render_login_page()
    st.stop()


def _login_error(message):
    """Sign-in problems are pop-ups, not page blocks: a page block would linger, faded, on the chat screen while
    it loads after a later successful sign-in."""
    st.toast(message, icon=":material/error:", duration="long")


def _render_login_page():
    shell = st.empty()
    with shell.container(key="login_shell"):
        brand()
        page_heading("YOUR OPERATIONS. CONNECTED.", "Welcome back", "Sign in to your manufacturing workspace.")
        with st.form("login_form"):
            username = st.text_input("Username", placeholder="Enter your username")
            password = st.text_input("Password", type="password", placeholder="Enter your password")
            submitted = st.form_submit_button("Sign in", type="primary", width="stretch")
        st.caption(f"Sessions expire after {_idle_minutes()} minutes of inactivity")
    if submitted:
        try:
            with st.spinner("Signing in…"):          # shown under the form while the password is checked
                user = login(username, password, channel="web", client=_client_address())
        except LoginLocked as exc:
            minutes = max(1, (exc.retry_after + 59) // 60)
            _login_error(f"Too many failed sign-in attempts. Try again in about {minutes} minute(s).")
            return
        except PasswordKeyNotConfigured:
            _login_error("Password verification is not configured on this server. Contact the administrator.")
            return
        except AuthenticationProviderUnavailable:
            _login_error("Sign-in is temporarily unavailable.")
            return
        if not user:
            _login_error("Incorrect username or password.")
        else:
            _login_user(user)
            if user["role"] == "unassigned":
                st.toast("Your account is authenticated, but its user type has no verified chatbot role. "
                         "Ask an administrator to assign one.", icon=":material/warning:", duration="long")
            # replace the form at once so the user sees progress, not the old form, while the workspace loads
            with shell.container(key="login_shell_busy"):
                brand()
                page_heading("YOUR OPERATIONS. CONNECTED.", "Signing you in…", "Loading your manufacturing workspace.")
            st.rerun()


def render_logout_button():
    user = current_user()
    if not user:
        return
    with st.sidebar:
        st.markdown("### Account")
        if user.get("_development_auth"):
            st.write(f"Development identity: **{user['username']}** ({user['role']})")
            st.warning("Password login is bypassed in local development mode.")
            st.caption("Machine access still follows this account's existing permissions.")
            return
        st.write(f"Signed in as **{user['username']}** ({user['role']})")
        st.caption(f"Sessions expire after {_idle_minutes()} minutes of inactivity.")
        if st.button("Log out", icon=":material/logout:", width="stretch"):
            _forget_session()
            _clear_user_scoped_state()
            st.session_state.pop("user", None)
            st.rerun()


def render_machine_access_management(all_machines):
    """Explain that account roles and machine scope are managed in FactoryDB."""
    actor = current_user()
    if not actor or actor["role"] != "admin":
        return
    st.markdown("#### Account and machine access")
    st.info("User types and machine permissions are read directly for each request from the plant system, where they are managed; this assistant does not create, copy, or edit user or machine-permission records.")
    st.caption("Feature permissions that are not mapped yet remain unavailable in this assistant until their authorization contract is verified.")
