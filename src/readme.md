# Manufacturing AI Assistant: application notes

This folder holds the Manufacturing AI Assistant application. For what it does and how to install and start it, see the [README at the repository root](../README.md). This page covers sign-in, permissions and data access.

## Sign-in and permissions

- Users sign in with their factory account. The password is checked directly against the factory system's `public.usermanager` table, using the factory system's own password decryption. No separate user accounts or permissions are kept.
- The factory user types map to chatbot roles: `1` Admin, `2` Supervisor (Manager in the chatbot), `3` Operator. Type `0` has no documented meaning; such a user can sign in but sees no machine data until an admin assigns a role.
- Every data request checks the user's role and machine assignments. Admins do not skip the machine check. The chat and the REST API use the same rules.
- Chat history and audit events are kept in memory only.

## Data access

- All machine data is read from the existing `factory` PostgreSQL database through a read-only connection. Use a restricted database role, never the superuser. The application never changes the factory data.
- If a query fails, the user gets a clear error message. The application never makes up numbers.
- Current machine status comes from the factory system's dashboard query, and is shown as current only when the latest machine record is recent enough. There is no built-in simulation.
- Excel and PDF reports are built in `dashboard/reports.py` from the same checked results as the chat answer.
- API service-account keys are optional. Only if you use them, apply `database/postgres_app_schema.sql` once in the `factory` database as a schema owner. The application never creates or changes tables on startup.

## Tests

Unit and adapter tests are in `tests/` and `tests/factory_data_p2/`. Tests that build a throw-away PostgreSQL schema run only when a non-production test database is configured, and refuse to run against any other database.
