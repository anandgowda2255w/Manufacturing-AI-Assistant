# Manufacturing AI Assistant: PostgreSQL access

Manufacturing AI Assistant uses the existing `factory` PostgreSQL database for machine data, the factory sign-in and machine-selection data. It does not need a second database and does not duplicate users or permissions.

Sign-in reads `public.usermanager(userid, fullname, usertype, password1)`. The factory schema has no verified account-active column. User types 1/2/3 map to Admin/Supervisor/Operator. Unknown types are denied.

Machine permissions read `usertype`, `operatormachines` and `machineselected` on every request. Operators need an explicit `&&`-delimited operator machine list. Admins and supervisors get their `&&`-delimited machine selection, or every `devicesettings` machine when the selection is blank or undelimited, matching the factory system's `Utility.GetUserIDStringQuery` fallback. The meanings of the `userpermissions` flags have not been established, so no feature permissions are taken from them.

Use a restricted application role with read-only access to the factory tables it needs, including the `password1` column for sign-in and the machine, configuration and production tables. Database transactions are read-only by default. The optional service-account schema (`postgres_app_schema.sql`) supports service API keys only; create it inside `factory` only if that feature is used. It is never created at startup and does not give access to machine data.

No factory schema or data is changed by the application. Conversation context stays in memory, and security events are not stored.
