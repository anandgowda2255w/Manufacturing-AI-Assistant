# MCP server

A small MCP server that lets Claude / ChatGPT read the factory data through **fixed, read-only tools**.
Every tool calls the existing assistant calculation code in `../src`. The server writes **no SQL** of its own.

## Tools

| Tool | Calls (existing code in `src`) | Inputs |
|---|---|---|
| `list_machines` | `analytics/engine/catalogue.py` `get_all_machines` | none |
| `get_machine_status` | `backend/function_registry.py` `get_current_machine_status` | `machine_id` or all machines, `states` (current only) |
| `get_oee` | `analytics/engine/oee.py` `calculate_oee` | `machine_id`, `start_date`, `end_date` |
| `get_downtime` | `analytics/engine/downtime.py` `get_machine_downtime` | `machine_id`, `start_date`, `end_date` |
| `get_alarms` | `backend/function_registry.py` `get_machine_alarm_history` | `machine_id`, `start_date`, `end_date` |
| `get_part_count` | `analytics/engine/production.py` `get_machine_production_summary` (Production screen) | `machine_id`, `start_date`, `end_date` |
| `get_oee_analytics` | `backend/function_registry.py` `get_oee_analytics` (whole plant OEE) | start_date, end_date |
| `get_downtime_analytics` | `backend/function_registry.py` `get_downtime_analytics` (whole plant downtime) | start_date, end_date |
| `get_rejection_analytics` | `backend/function_registry.py` `get_rejection_analytics` (whole plant rejections) | start_date, end_date |
| `get_production_summary` | `backend/function_registry.py` `get_production_summary` (parts made by all or named machines) | start_date, end_date, machine_ids |
| `get_alarm_analytics` | `backend/function_registry.py` `get_alarm_analytics` (whole plant alarms) | start_date, end_date |
| `get_plant_setup_time` | `backend/function_registry.py` `get_plant_setup_time` (whole plant setup time) | start_date, end_date |
| `get_machine_rejection` | `backend/function_registry.py` `get_machine_rejection` (rejections of one machine) | machine_id, start_date, end_date |
| `get_machine_setup_time` | `backend/function_registry.py` `get_machine_setup_time` (setup time of named machines) | machine_ids, start_date, end_date |
| `get_status_history` | `backend/function_registry.py` `get_status_history` (past running, idle, alarm and offline time) | start_date, end_date, machine_ids |
| `investigate_machine_performance` | `backend/function_registry.py` `investigate_machine_performance` (why a machine lost time and output) | machine_id, start_date, end_date |
| `compare_machine_analytics` | `backend/function_registry.py` `compare_machine_analytics` (compare machines) | start_date, end_date, machine_ids |
| `rank_machines_by_metric` | `backend/function_registry.py` `rank_machines_by_metric` (best and worst machines) | metric, start_date, end_date, order, limit, machine_ids |
| `get_metric_trend` | `backend/function_registry.py` `get_metric_trend` (trend per day, week, month, quarter or year) | metric, start_date, end_date, granularity, machine_ids, threshold |
| `get_shift_analytics` | `backend/function_registry.py` `get_shift_analytics` (results per shift) | start_date, end_date, machine_id, metric |
| `get_part_wise_oee` | `backend/function_registry.py` `get_part_wise_oee` (OEE per program, product and work order) | machine_id, start_date, end_date, granularity, filters |
| `get_operator_wise_oee` | `backend/function_registry.py` `get_operator_wise_oee` (OEE per operator ID) | machine_id, start_date, end_date, granularity, operator_id |
| `get_work_order_production` | `backend/function_registry.py` `get_work_order_production` (production per work order) | machine_id, start_date, end_date, granularity, filters |
| `get_production_order_progress` | `backend/function_registry.py` `get_production_order_progress` (ERP production order tasks) | all optional: order, status, dates, machine_ids |
| `get_production_output` | `backend/function_registry.py` `get_production_output` (recorded output quantities) | all optional: dates, status, machine_ids |
| `get_data_coverage` | `backend/function_registry.py` `get_data_coverage` (which dates have records) | machine_ids (optional) |

- Dates are `YYYY-MM-DD` production days, inclusive.
- Machine access follows the factory system's own `usermanager` permissions for the user in `FACTORY_MCP_USER_ID`.
- When a period has no records, the tool returns `state: NO_DATA` plus an explicit
  `answer_rule: "NO DATA: ... do not estimate"` line, and the server instructions tell the AI never to guess.

## Configuration

Copy `mcp_server/.env.example` to `mcp_server/.env` and fill it in (never commit `.env`). The server also loads `src/.env` (same settings as the assistant app).

| Variable | Meaning |
|---|---|
| `FACTORY_MCP_DSN` | Read-only factory login (`mfgai_reader`), used in every mode.  If it is missing, the login in `src/.env` is used and a warning is shown. |
| `FACTORY_MCP_USER_ID` | The factory user (`usermanager.userid`) whose machine permissions apply. |

## Setup (Windows)

1. Install the SDK into the project venv (from the repo root):
   ```powershell
   venv\Scripts\python.exe -m pip install -r mcp_server\requirements.txt
   ```
2. Quick start check (should show the server running on `http://127.0.0.1:8765`, with no errors):
   ```powershell
   venv\Scripts\python.exe mcp_server\factory_data_mcp.py --http
   ```
   Stop it with Ctrl+C. Without `--http` the server waits silently on stdin. That is normal, because Claude Desktop starts it that way.

## Option 1: Claude Desktop (local connector)

1. Install Claude Desktop: https://claude.ai/download
2. Open **Settings → Desktop app → Extensions → Manage → Edit config**. This opens the folder with `claude_desktop_config.json`
   (`%LOCALAPPDATA%\Claude-Data\<profile>\claude_desktop_config.json` on Windows; older installs use `%APPDATA%\Claude\`).
3. Add the server (use your own absolute paths; keep the double backslashes):
   ```json
   {
     "mcpServers": {
       "factory": {
         "command": "C:\\path\\to\\manufacturing-ai-assistant\\venv\\Scripts\\python.exe",
         "args": ["C:\\path\\to\\manufacturing-ai-assistant\\mcp_server\\factory_data_mcp.py"],
         "env": { "FACTORY_MCP_USER_ID": "factory" }
       }
     }
   }
   ```
4. Fully quit Claude Desktop (tray icon → Quit) and start it again.
5. In a new chat, open the tools/connectors menu: **factory** should be listed with 26 tools.
6. Ask, for example:
   - "Which machines can you see?"
   - "What is the OEE of HMC -2 on 2026-12-01?"
   - "Top downtime reasons for HMC -2 yesterday?"
   - "How many parts did HMC -2 make between 2026-11-24 and 2026-11-30?"
   - No-data test: "What was the OEE of HMC -2 on 2019-01-01?" (expected: says there is no data)

If the server does not appear, open **Settings → Desktop app → Extensions → Manage** and select **factory**. It shows the server's status and has a **View logs** button.

Official guide: https://modelcontextprotocol.io/docs/develop/connect-local-servers

## HTTP mode

```powershell
venv\Scripts\python.exe mcp_server\factory_data_mcp.py --http --port 8765
```
Endpoint: `http://127.0.0.1:8765/mcp`. This has **no login**, so keep it on localhost only.
Exposing it on the internet (Option 3) requires HTTPS and OAuth first.

## Option 3: web and mobile (Auth0 login + HTTPS tunnel)

`--auth` mode accepts only Auth0 access tokens for our API, maps each Auth0 user to a factory
user, reads the factory system with the read-only `mfgai_reader` login and listens on 127.0.0.1 only
(the tunnel is the only way in). It refuses to start if any setting below is missing or still a
`<placeholder>`, or if the DB login is not `mfgai_reader`.

`mcp_server/.env` (never commit it):

| Setting | Value |
|---|---|
| `FACTORY_MCP_DSN` | `host=... port=5432 dbname=Factory user=mfgai_reader password=...` |
| `AUTH0_DOMAIN` | your tenant, e.g. `dev-abc123.us.auth0.com` |
| `AUTH0_AUDIENCE` | `https://factory-mcp` (the Auth0 API identifier) |
| `FACTORY_MCP_USER_MAP` | JSON, Auth0 user id to the factory user, e.g. `{"auth0\|abc123": "factory"}` |

Run (two terminals):

```powershell
cloudflared tunnel --url http://127.0.0.1:8765
```
```powershell
venv\Scripts\python.exe mcp_server\factory_data_mcp.py --http --auth --port 8765 --public-url https://<name>.trycloudflare.com
```

Connector URL for Claude / ChatGPT: `https://<name>.trycloudflare.com/mcp`.
A quick tunnel gets a new name on every start, so the server and the connector must be updated each time.
