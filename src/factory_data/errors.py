"""Sanitised data-source errors.

Driver exceptions (psycopg2) can contain the host name, user name, database name or
parts of the connection string. They are classified here and NEVER shown: callers
only ever see a fixed category message. The original exception is not chained.
"""
from __future__ import annotations


class FactoryDataSourceError(RuntimeError):
    """Base class: the FactoryDB data source could not be used."""
    category = "SOURCE_ERROR"
    public_message = "The FactoryDB data source could not be used."

    def __init__(self, message=None):
        """``message`` must be a fixed, secret-free string chosen by MFGAI code."""
        if message:
            self.public_message = message
        super().__init__(self.public_message)

    @property
    def message(self) -> str:
        return self.public_message


class FactoryConfigurationError(FactoryDataSourceError):
    """Configuration problem (missing/invalid settings)."""
    category = "SOURCE_CONFIGURATION"


class SourceNotConfigured(FactoryConfigurationError):
    category = "SOURCE_NOT_CONFIGURED"
    public_message = "The FactoryDB database is not configured (MFGAI_FACTORY_DSN is not set)."


class SourceInvalidConfiguration(FactoryConfigurationError):
    category = "SOURCE_INVALID_CONFIGURATION"
    public_message = "The FactoryDB database configuration is invalid."


class SourceUnreachable(FactoryDataSourceError):
    category = "SERVER_UNREACHABLE"
    public_message = ("The FactoryDB database server could not be reached (network, firewall, host "
                      "name or PostgreSQL service).")


class SourceTimeout(FactoryDataSourceError):
    category = "TIMEOUT"
    public_message = "The FactoryDB database did not respond in time."


class SourceAuthenticationFailed(FactoryDataSourceError):
    category = "AUTHENTICATION_FAILED"
    public_message = "The FactoryDB database rejected the configured credentials."


class SourceHostNotAllowed(FactoryDataSourceError):
    category = "HOST_NOT_ALLOWED"
    public_message = ("The FactoryDB database server rejected this client machine "
                      "(pg_hba.conf / access rules).")


class SourceDatabaseNotFound(FactoryDataSourceError):
    category = "DATABASE_NOT_FOUND"
    public_message = "The configured FactoryDB database name does not exist on the server."


class SourcePermissionDenied(FactoryDataSourceError):
    category = "PERMISSION_DENIED"
    public_message = "The database account is not permitted to read a required table or view."


class SourceSchemaMismatch(FactoryDataSourceError):
    category = "SCHEMA_MISMATCH"
    public_message = ("A required FactoryDB table, view or column does not exist in this database "
                      "(wrong database or different FactoryDB version).")


class SourceRangeNeedsDailyViews(FactoryDataSourceError):
    """Raised BEFORE querying: the window is too long to evaluate FactoryDB's daily-view SELECT inline."""
    category = "DAILY_VIEWS_REQUIRED_FOR_RANGE"
    public_message = ("This period is too long to calculate without FactoryDB's daily report views: the views are "
                      "missing for most of these dates and recomputing them from raw history would exceed the "
                      "database time limit. Choose a shorter custom date range, or ask the FactoryDB administrator "
                      "to materialize the daily views for this history.")


class SourceQueryFailed(FactoryDataSourceError):
    category = "QUERY_FAILED"
    public_message = "A FactoryDB database query failed."


def classify(exc: BaseException) -> FactoryDataSourceError:
    """Map any exception raised while using the database to a sanitised error."""
    if isinstance(exc, FactoryDataSourceError):
        return exc
    code = getattr(exc, "pgcode", None) or ""
    text = str(exc).lower()
    name = type(exc).__name__
    if code == "57014" or "statement timeout" in text or "canceling statement" in text:
        return SourceTimeout()
    if code == "42501" or name == "InsufficientPrivilege":
        return SourcePermissionDenied()
    if code in ("42P01", "42703") or name in ("UndefinedTable", "UndefinedColumn"):
        return SourceSchemaMismatch()
    if code in ("28P01", "28000") or "password authentication failed" in text or \
            "authentication failed" in text or ("role" in text and "does not exist" in text):
        return SourceAuthenticationFailed()
    if "no pg_hba.conf entry" in text:
        return SourceHostNotAllowed()
    if "database" in text and "does not exist" in text:
        return SourceDatabaseNotFound()
    if "timeout expired" in text or "timed out" in text:
        return SourceTimeout()
    if name in ("OperationalError", "InterfaceError") or isinstance(exc, (ConnectionError, OSError)):
        return SourceUnreachable()
    if name in ("ProgrammingError", "DataError", "InternalError", "Error", "DatabaseError",
                "IntegrityError", "NotSupportedError", "SyntaxError"):
        return SourceQueryFailed()
    return SourceQueryFailed()


def describe_error(exc: BaseException) -> str:
    """Safe text for a user-visible message."""
    if isinstance(exc, FactoryDataSourceError):
        return exc.public_message
    return type(exc).__name__


def error_code(exc: BaseException) -> str:
    """reason_code for a Result built from an exception."""
    return exc.category if isinstance(exc, FactoryDataSourceError) else "SOURCE_READ_FAILED"
