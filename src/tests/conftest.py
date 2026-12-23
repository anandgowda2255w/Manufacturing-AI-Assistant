import os
import sys
import importlib.util
import types

import pytest

PROJECT_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)

if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

ANALYTICS_DIR = os.path.join(PROJECT_ROOT, "analytics")

if ANALYTICS_DIR not in sys.path:
    sys.path.insert(0, ANALYTICS_DIR)

# --- isolation -----------------------------------------------------------------------------------------
# Tests must opt in to an explicitly dedicated PostgreSQL test database. This
# target is only for the synthetic P2 fixture; application tests use fakes.
_test_pg_dsn = os.environ.get("MFGAI_TEST_PG_DSN", "").strip()
_test_db_name = os.environ.get("MFGAI_TEST_PG_DATABASE", "").strip()
os.environ.pop("MFGAI_TEST_APP_DSN", None)
os.environ.pop("MFGAI_TEST_APP_DATABASE", None)
if _test_pg_dsn:
    if not _test_db_name or "test" not in _test_db_name.lower():
        raise RuntimeError("MFGAI_TEST_PG_DATABASE must explicitly identify an isolated test database.")
elif _test_db_name:
    raise RuntimeError("MFGAI_TEST_PG_DATABASE cannot be set without MFGAI_TEST_PG_DSN.")

# Pure unit tests do not open PostgreSQL connections. If psycopg2 is absent,
# provide a test-only guard so importing token/audit helpers does not require
# the driver; any accidental database connection fails immediately. An
# explicitly configured PostgreSQL test target always requires the real driver.
if not _test_pg_dsn and importlib.util.find_spec("psycopg2") is None:
    _pg_stub = types.ModuleType("psycopg2")
    class _UnexpectedDatabaseConnection(AssertionError):
        pass
    class _IntegrityError(Exception):
        pass
    def _forbid_connection(*args, **kwargs):
        raise _UnexpectedDatabaseConnection("A database connection was attempted by a PostgreSQL-free unit test.")
    _pg_stub.connect = _forbid_connection
    _pg_stub.IntegrityError = _IntegrityError
    sys.modules["psycopg2"] = _pg_stub
# No test may reach a real FactoryDB database or pick up a developer's provider choice.
# Application modules call load_dotenv(), which re-adds any key ABSENT from os.environ, so
# popping is not enough: a developer .env would re-inject the real DSN, the development
# login bypass and API keys. Present-but-empty values are never overridden by load_dotenv.
for _var in ("MFGAI_FACTORY_DSN", "MFGAI_LIVE_STATUS",
             "MFGAI_LIVE_STALE_AFTER_SECONDS", "MFGAI_LIVE_STALE_MULTIPLIER",
             "MFGAI_APP_DSN", "MFGAI_FACTORY_AUTH_URL", "MFGAI_DEV_USERNAME", "MFG_GROQ_API_KEY",
             "MFG_LLM_PROVIDERS", "MFG_OPENAI_COMPAT_BASE_URL", "MFG_OPENAI_COMPAT_API_KEY",
             "MFG_OPENAI_COMPAT_MODEL", "MFG_CUSTOM_PROVIDER"):
    os.environ[_var] = ""
os.environ["MFGAI_ENV"] = "test"
os.environ["MFGAI_AUDIT_DIR"] = "off"                    # tests never write to the real audit trail
os.environ["MFGAI_AUTH_MODE"] = "factory"


# Some test modules read the machine catalogue while being COLLECTED (before any fixture runs).
from backend import manufacturing_source as _ms          # noqa: E402
from tests.support.fake_factory_data import make_service as _make_service  # noqa: E402
_ms.set_service_for_testing(_make_service())


# The assistant's internal pipeline (process_query without a user) is fail-closed in production. The test-suite that
# drives it directly opts in explicitly; tests of the secure behaviour remove this variable.
os.environ["MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE"] = "1"
os.environ["MFGAI_TOKEN_SECRET"] = "test-only-token-secret-0123456789-abcdef"


def pytest_configure(config):
    config.addinivalue_line("markers", "real_source: do not install the synthetic FactoryDB service; use the real "
                                       "manufacturing_source behaviour (configuration/outage tests)")


@pytest.fixture(autouse=True)
def _synthetic_factory_data_service(request):
    """Manufacturing reads need a FactoryDB service. Tests get a SYNTHETIC one (tests/support/fake_factory_data.py)
    unless they opt out with @pytest.mark.real_source. The application never builds it."""
    from backend import manufacturing_source
    if request.node.get_closest_marker("real_source"):
        manufacturing_source.reset_for_testing()
        yield
        manufacturing_source.reset_for_testing()
        return
    from tests.support.fake_factory_data import make_service
    manufacturing_source.set_service_for_testing(make_service())
    yield
    manufacturing_source.reset_for_testing()


TEST_FACTORY_PASSWORD_KEY = "TestOnlyKey16chr"  # synthetic; never FactoryDB's real key


@pytest.fixture(autouse=True)
def _login_test_isolation(monkeypatch):
    """Synthetic FactoryDB password key and a clean login throttle for every test."""
    monkeypatch.setenv("MFGAI_FACTORY_PASSWORD_KEY", TEST_FACTORY_PASSWORD_KEY)
    monkeypatch.setenv("MFGAI_HUMANIZE_ANSWERS", "off")       # unit tests never call a real language model
    try:
        from backend import login_guard
    except ModuleNotFoundError:
        yield
        return
    login_guard.throttle.reset()
    yield
    login_guard.throttle.reset()


@pytest.fixture(autouse=True)
def _ephemeral_mfgai_identities(monkeypatch):
    """Use test-only identities/assignments; never create PostgreSQL test users implicitly."""
    from backend import auth, authorization
    from tests.support import test_identities

    test_identities.reset()
    authorization.configure_permission_provider_for_testing(test_identities.get_grants)
    monkeypatch.setattr(auth, "get_user_by_id", test_identities.get_user_by_id)
    monkeypatch.setattr(auth, "get_user_by_username", test_identities.get_user_by_username)
    try:
        from backend import security
    except ModuleNotFoundError as exc:
        if exc.name != "psycopg2":
            raise
    else:
        monkeypatch.setattr(security, "principal_for_user_id", test_identities.principal_for_user_id)
        monkeypatch.setattr(security, "authenticate_service_key", test_identities.service_principal)
    # Importing backend.security installs the production no-op audit sinks;
    # install the in-memory sink only after that import has completed.
    test_identities.reset_audit()
    yield
    authorization.configure_permission_provider_for_testing(None)
    from factory_data import audit
    audit.set_sinks()
    test_identities.reset()
