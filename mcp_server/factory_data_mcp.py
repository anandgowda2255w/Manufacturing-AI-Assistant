"""FactoryDB MCP server (R&D).

Exposes a small set of FIXED, READ-ONLY tools to Claude / ChatGPT. Every tool calls the existing, tested
MFGAI/FactoryDB calculation code in ../src - this file writes no SQL of its own.

Run (local, for Claude Desktop - started by Claude Desktop itself):
    venv\\Scripts\\python.exe mcp_server\\factory_data_mcp.py

Run as an HTTP server (ChatGPT / remote tests):
    venv\\Scripts\\python.exe mcp_server\\factory_data_mcp.py --http --port 8765

Run for web and mobile (Option 3: behind an HTTPS tunnel, Auth0 login required on every call):
    venv\\Scripts\\python.exe mcp_server\\factory_data_mcp.py --http --auth --public-url https://<tunnel-host>

Configuration (from mcp_server/.env, never committed; see .env.example):
    FACTORY_MCP_DSN         read-only FactoryDB login (mfgai_reader); replaces MFGAI_FACTORY_DSN from src/.env
    FACTORY_MCP_USER_ID     FactoryDB user (usermanager.userid) whose machine permissions apply to every local call

Extra configuration for --auth (same file):
    AUTH0_DOMAIN            Auth0 tenant domain, e.g. my-tenant.us.auth0.com
    AUTH0_AUDIENCE          Auth0 API identifier, e.g. https://factory-mcp
    FACTORY_MCP_USER_MAP    JSON {"<Auth0 user id (sub)>": "<FactoryDB userid>"}; only these users may call tools
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import date
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.normpath(os.path.join(HERE, "..", "src"))
sys.path.insert(0, SRC)

# stdio transport uses stdout for the protocol: all logging must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(HERE, ".env"))          # read first: its values win over src/.env
load_dotenv(os.path.join(SRC, ".env"))

_MCP_DSN = (os.environ.get("FACTORY_MCP_DSN") or "").strip()
if _MCP_DSN and "<" not in _MCP_DSN:
    os.environ["MFGAI_FACTORY_DSN"] = _MCP_DSN      # read-only login for every FactoryDB read, in every mode
else:
    logging.warning("FACTORY_MCP_DSN is not set in mcp_server/.env: using the database login from src/.env.")

from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from analytics.engine.catalogue import get_all_machines  # noqa: E402
from analytics.engine.downtime import get_machine_downtime  # noqa: E402
from analytics.engine.oee import calculate_oee  # noqa: E402
from analytics.engine.production import get_machine_production_summary  # noqa: E402
from backend.authorization import get_authorized_machine_ids  # noqa: E402
from backend.function_registry import get_current_machine_status, get_machine_alarm_history  # noqa: E402
from backend.manufacturing_source import ManufacturingSourceUnavailable  # noqa: E402
from llm.tool_executor import execute_tool  # noqa: E402

INSTRUCTIONS = (
    "FactoryDB manufacturing data. Use ONLY numbers returned by these tools. "
    "If a tool returns state NO_DATA, say plainly that there is no data for that machine and period - "
    "never estimate, guess or fill in numbers. If a tool returns an error, report the message as given. "
    "Dates are YYYY-MM-DD production days. Call list_machines first if the machine ID is not known."
)

mcp = MCPServer(name="FactoryDB", instructions=INSTRUCTIONS, version="0.1.0")
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=False)

NO_DATA_STATES = {"NO_DATA"}
_INTERNAL_KEYS = {"factory"}          # engine diagnostics: noise for the AI, not part of the answer


# --auth mode: Auth0 user id (token "sub") -> FactoryDB userid. None = local modes (fixed FACTORY_MCP_USER_ID).
_AUTH_USER_MAP: Optional[Dict[str, str]] = None


# ---------------------------------------------------------------- helpers
def _user_id() -> Optional[str]:
    if _AUTH_USER_MAP is not None:
        token = get_access_token()
        return _AUTH_USER_MAP.get(token.subject) if token is not None and token.subject else None
    return (os.environ.get("FACTORY_MCP_USER_ID") or "").strip() or None


def _no_user_error() -> Dict[str, Any]:
    if _AUTH_USER_MAP is not None:
        return {"status": "error", "state": "UNAUTHORIZED", "reason_code": "MCP_USER_NOT_ALLOWED",
                "message": "This signed-in user is not allowed to use FactoryDB data."}
    return {"status": "error", "state": "UNAUTHORIZED", "reason_code": "MCP_USER_NOT_CONFIGURED",
            "message": "The FactoryDB MCP server has no user configured (FACTORY_MCP_USER_ID)."}


def _machine_key(text: str) -> Tuple[Any, ...]:
    """Letters and numbers only, ignoring case, spaces, punctuation and leading zeros: 'hmc-02' = 'HMC -2'."""
    key: list = []
    for part in re.findall(r"[A-Z]+|[0-9]+", str(text).upper()):
        if part.isdigit():
            key.append(int(part))
        elif key and isinstance(key[-1], str):
            key[-1] += part
        else:
            key.append(part)
    return tuple(key)


def _resolve_machine(machine_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """(full machine ID, None) when allowed, otherwise (input, error envelope).

    Accepts the full ID, the machine name ('hmc-2') or the short ID ('M01'). Only machines allowed by FactoryDB's own
    usermanager permissions are considered; when several match, it returns an error instead of picking one."""
    uid = _user_id()
    if uid is None:
        return machine_id, _no_user_error()
    allowed = {m.upper(): m for m in get_authorized_machine_ids(uid)}
    exact = allowed.get(str(machine_id).strip().upper())
    if exact:
        return exact, None

    try:
        machines = [m for m in get_all_machines() if m["machine_id"].upper() in allowed]
    except ManufacturingSourceUnavailable as exc:
        return machine_id, {"status": "error", "state": "UNAVAILABLE", "reason_code": exc.category,
                            "message": exc.message}
    key = _machine_key(machine_id)
    is_short_id = len(key) >= 2 and isinstance(key[0], str)
    found = [m for m in machines if key and (
        _machine_key(m["machine_name"]) == key
        or (is_short_id and _machine_key(m["machine_id"])[-len(key):] == key))]
    if len(found) == 1:
        return found[0]["machine_id"], None
    if found:
        options = ", ".join(f"{m['machine_name']} ({m['machine_id']})" for m in found)
        return machine_id, {"status": "error", "state": "INVALID_INPUT", "reason_code": "MACHINE_AMBIGUOUS",
                            "message": f"'{machine_id}' matches more than one machine: {options}. "
                                       "Use the full machine_id."}
    return machine_id, {"status": "error", "state": "UNAUTHORIZED", "reason_code": "MACHINE_ACCESS_DENIED",
                        "message": f"Machine '{machine_id}' is not available to this user. "
                                   "Call list_machines to see the available machines."}


def _check_dates(start_date: str, end_date: str) -> Optional[Dict[str, Any]]:
    try:
        s, e = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "INVALID_DATE",
                "message": "Dates must be in YYYY-MM-DD format."}
    if e < s:
        return {"status": "error", "state": "INVALID_INPUT", "reason_code": "INVALID_DATE_RANGE",
                "message": "end_date must be on or after start_date."}
    return None


def _strip(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if k not in _INTERNAL_KEYS}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _finish(result: Dict[str, Any], what: str, who: str, period: str) -> str:
    """Return the engine result as JSON, with an unmistakable NO DATA line when nothing was recorded."""
    result = _strip(result)
    if isinstance(result, dict) and result.get("state") in NO_DATA_STATES:
        result["answer_rule"] = (f"NO DATA: FactoryDB has no {what} for {who} {period}. "
                                 "Tell the user there is no data; do not estimate.")
    return json.dumps(result, default=str, ensure_ascii=False)


def _run(fn: Callable[[], Dict[str, Any]], what: str, who: str, period: str) -> str:
    try:
        return _finish(fn(), what, who, period)
    except ManufacturingSourceUnavailable as exc:
        return json.dumps({"status": "error", "state": "UNAVAILABLE", "reason_code": exc.category,
                           "message": exc.message})


def _check_no_history(result: Dict[str, Any], ids: List[str], start: Optional[str],
                      end: Optional[str]) -> Dict[str, Any]:
    """Some functions report a read error for a period without any records. When FactoryDB confirms that none of the
    machines has history in the period, say NO_DATA; every other error is passed on unchanged."""
    if not start or not isinstance(result, dict) or result.get("state") not in ("UNAVAILABLE", "ERROR"):
        return result
    coverage = execute_tool("get_data_coverage", {"machine_ids": ids}, user_id=_user_id())
    rows = (coverage.get("data") or {}).get("machines")
    if rows and all(not r["has_records"] or end < r["first_record"][:10] or start > r["last_record"][:10] for r in rows):
        return {"status": "error", "state": "NO_DATA", "reason_code": "NO_MATCHING_RECORDS",
                "message": "No history was recorded in that period."}
    return result


def _period_tool(engine_fn, what: str, machine_id: str, start_date: str, end_date: str, **kw) -> str:
    err = _check_dates(start_date, end_date)
    if not err:
        machine_id, err = _resolve_machine(machine_id)
    if err:
        return json.dumps(err)
    period = f"from {start_date} to {end_date}"
    return _run(lambda: _shorten(_check_no_history(engine_fn(machine_id, start_date, end_date, **kw), [machine_id],
                                                   start_date, end_date)), what, f"machine {machine_id}", period)


# ---------------------------------------------------------------- tools
@mcp.tool(annotations=READ_ONLY)
def list_machines() -> str:
    """List the FactoryDB machines this user may query (machine_id and machine_name).
    Use it to find the correct machine_id before calling the other tools."""
    uid = _user_id()
    if uid is None:
        return json.dumps(_no_user_error())
    try:
        allowed = {m.upper() for m in get_authorized_machine_ids(uid)}
        machines = [m for m in get_all_machines() if m["machine_id"].upper() in allowed]
    except ManufacturingSourceUnavailable as exc:
        return json.dumps({"status": "error", "state": "UNAVAILABLE", "message": exc.message})
    return json.dumps({"status": "success", "count": len(machines), "machines": machines})


@mcp.tool(annotations=READ_ONLY)
def get_machine_status(machine_id: Optional[str] = None,
                       states: Optional[List[Literal["WORKING", "IDLE", "ALARM", "OFFLINE"]]] = None) -> str:
    """CURRENT status of one machine, or of all machines when machine_id is empty (WORKING, IDLE, ALARM, OFFLINE), with
    active downtime reason or alarm and the time of the last update. states: only machines in these states, e.g.
    ["IDLE", "ALARM", "OFFLINE"] for stopped machines. This is live status only - it has no date parameter."""
    ids, err = _scope([machine_id] if machine_id else None)
    if err:
        return json.dumps(err)

    def status() -> Dict[str, Any]:
        result = get_current_machine_status(machine_ids=ids, states=states)
        for row in (result.get("data") or []) if len(ids) > 1 else []:
            for k in ("dashboard_row",) + _REPEATED_KEYS:
                row.pop(k, None)
        return result
    return _run(status, "current status",
                f"machine {ids[0]}" if machine_id else "any machine", "now")


@mcp.tool(annotations=READ_ONLY)
def get_oee(machine_id: str, start_date: str, end_date: str) -> str:
    """OEE of one machine for a period of production days (YYYY-MM-DD, inclusive), calculated with FactoryDB's
    rules: OEE %, availability %, performance %, quality %, utilization %, part and rejection counts.
    For one day, use the same date for start_date and end_date."""
    return _period_tool(calculate_oee, "OEE data", machine_id, start_date, end_date)


@mcp.tool(annotations=READ_ONLY)
def get_downtime(machine_id: str, start_date: str, end_date: str) -> str:
    """Downtime of one machine for a period of production days (YYYY-MM-DD, inclusive): total downtime minutes
    and minutes per downtime reason, plus running and offline minutes."""
    return _period_tool(get_machine_downtime, "downtime data", machine_id, start_date, end_date)


@mcp.tool(annotations=READ_ONLY)
def get_alarms(machine_id: str, start_date: str, end_date: str) -> str:
    """Alarm history of one machine for a period of production days (YYYY-MM-DD, inclusive):
    alarm codes, how often they occurred and how long they lasted."""
    return _period_tool(get_machine_alarm_history, "alarm data", machine_id, start_date, end_date)


@mcp.tool(annotations=READ_ONLY)
def get_part_count(machine_id: str, start_date: str, end_date: str) -> str:
    """Part count (production) of one machine for a period of production days (YYYY-MM-DD, inclusive),
    as shown on FactoryDB's Production screen, with rejections and good parts where recorded."""
    err = _check_dates(start_date, end_date)
    if not err:
        machine_id, err = _resolve_machine(machine_id)
    if err:
        return json.dumps(err)
    return _run(lambda: _shorten(
                    get_machine_production_summary(machine_id, start_date, end_date, user_id=_user_id())),
                "production data", f"machine {machine_id}", f"from {start_date} to {end_date}")


_RAW_PART_KEYS = ("records", "daily")   # one row per part made (megabytes for a week); totals are kept
_MANY = 5                               # above this many machines, only each machine's totals are sent
_MAX_ROWS = 400
_REPEATED_KEYS = ("warnings", "window", "source", "data_class", "is_final", "definitions")


def _shorten(result: Dict[str, Any]) -> Dict[str, Any]:
    """Remove per-part rows, duplicates and repeated text so that an answer fits in a chat. Totals are never changed,
    and every list that is cut says how many rows it had."""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        return result
    for k in _RAW_PART_KEYS:
        data.pop(k, None)
    if "episodes" in data:
        data.pop("events", None)                                    # same rows as episodes
    machines = data.get("machines")
    many = isinstance(machines, (list, dict)) and len(machines) > _MANY
    if isinstance(machines, list):
        for m in machines:
            if not isinstance(m, dict):
                continue
            for k in _RAW_PART_KEYS:
                m.pop(k, None)
            if many and "daily_data" in m:
                m.pop("daily_data")
                m["coverage"] = (m.get("coverage") or {}).get("state")
        if many and "daily_data" in data:
            data.pop("daily_data")
            data.pop("shift_totals", None)                          # kept per machine
            data["detail_note"] = "For day-by-day figures, name up to 5 machines."
    elif many:                                                      # {machine_id: result envelope}
        shared = list(result.get("warnings") or [])
        for m in machines.values():
            if isinstance(m, dict):
                shared += [w for w in m.get("warnings") or [] if w not in shared]
                for part in (m, m.get("data")):
                    for k in _REPEATED_KEYS if isinstance(part, dict) else ():
                        part.pop(k, None)
        result["warnings"] = shared
    for k, keep in (("episodes", -50), ("latest_episodes", -50), ("by_code", 50)):
        _cut(data, k, keep)
    for k in list(data):
        _cut(data, k, _MAX_ROWS)
    return result


def _cut(data: Dict[str, Any], key: str, keep: int) -> None:
    """Keep the first ``keep`` rows of a list (negative: the last rows) and say so."""
    rows = data.get(key)
    if isinstance(rows, list) and len(rows) > abs(keep):
        data[key] = rows[:keep] if keep > 0 else rows[keep:]
        data[f"{key}_note"] = (f"Only the {'first' if keep > 0 else 'latest'} {abs(keep)} of {len(rows)} rows are "
                               "listed. Do not add these rows up; use the totals.")


# ---------------------------------------------------------------- tools that call the assistant's own function registry
Machines = Optional[List[str]]
Granularity = Literal["day", "shift"]


def _scope(machine_ids: Machines) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    """(full machine IDs, None) or ([], error). No machines named = every machine this user may see."""
    uid = _user_id()
    if uid is None:
        return [], _no_user_error()
    if not machine_ids:
        allowed = sorted(get_authorized_machine_ids(uid))
        if not allowed:
            return [], {"status": "error", "state": "UNAUTHORIZED", "reason_code": "NO_AUTHORIZED_MACHINES",
                        "message": "This user has no machines in FactoryDB."}
        return allowed, None
    ids: List[str] = []
    for name in machine_ids:
        full, err = _resolve_machine(name)
        if err:
            return [], err
        if full not in ids:
            ids.append(full)
    return ids, None


def _registry_tool(function: str, what: str, start_date: Optional[str], end_date: Optional[str],
                   machine_id: Optional[str] = None, machine_ids: Machines = None, plant: bool = False, **args) -> str:
    """Run one function of backend.function_registry exactly as the MFGAI assistant does.

    ``machine_id``: one machine. ``plant``: the function takes a machine list, which is always sent explicitly, so it
    can never fall back to machines outside this user's FactoryDB permissions."""
    err = _check_dates(start_date, end_date) if (start_date or end_date) else None
    if err:
        return json.dumps(err)
    if plant:
        ids, err = _scope(machine_ids)
        args["machine_ids"] = ids
        who = "the selected machines" if machine_ids else "any machine"
    else:
        machine_id, err = _resolve_machine(machine_id or "")
        args["machine_id"], ids = machine_id, [machine_id]
        who = f"machine {machine_id}"
    if err:
        return json.dumps(err)
    args.update(start_date=start_date, end_date=end_date)
    period = f"from {start_date} to {end_date}" if start_date else "in its records"
    return _run(lambda: _shorten(_check_no_history(execute_tool(function, args, user_id=_user_id()), ids, start_date,
                                                   end_date)), what, who, period)


# --- whole plant (every machine this user may see)
@mcp.tool(annotations=READ_ONLY)
def get_oee_analytics(start_date: str, end_date: str) -> str:
    """Plant-wide OEE, availability, performance and quality over all machines for a period (YYYY-MM-DD, inclusive).
    For one machine use get_oee."""
    return _registry_tool("get_oee_analytics", "OEE data", start_date, end_date, plant=True)


@mcp.tool(annotations=READ_ONLY)
def get_downtime_analytics(start_date: str, end_date: str) -> str:
    """Plant-wide downtime of all machines for a period (YYYY-MM-DD, inclusive). For one machine use get_downtime."""
    return _registry_tool("get_downtime_analytics", "downtime data", start_date, end_date, plant=True)


@mcp.tool(annotations=READ_ONLY)
def get_rejection_analytics(start_date: str, end_date: str) -> str:
    """Plant-wide rejected parts of all machines for a period (YYYY-MM-DD, inclusive).
    For one machine use get_machine_rejection."""
    return _registry_tool("get_rejection_analytics", "rejection data", start_date, end_date, plant=True)


@mcp.tool(annotations=READ_ONLY)
def get_production_summary(start_date: str, end_date: str, machine_ids: Machines = None,
                           calculation_method: Literal["production_screen", "reporting"] = "production_screen") -> str:
    """Parts produced by all machines, or by the named machines, for a period (YYYY-MM-DD, inclusive), as on FactoryDB's
    Production screen. Use calculation_method 'reporting' only when the user asks for the reporting/OEE calculation."""
    return _registry_tool("get_production_summary", "production data", start_date, end_date, plant=True,
                          machine_ids=machine_ids, calculation_method=calculation_method)


@mcp.tool(annotations=READ_ONLY)
def get_alarm_analytics(start_date: str, end_date: str) -> str:
    """Plant-wide alarm history for a period (YYYY-MM-DD, inclusive): total alarms, machines with the most alarms and
    the most frequent alarm codes. For one machine use get_alarms."""
    return _registry_tool("get_alarm_analytics", "alarm data", start_date, end_date, plant=True)


@mcp.tool(annotations=READ_ONLY)
def get_plant_setup_time(start_date: str, end_date: str) -> str:
    """Plant-wide setup time of all machines for a period (YYYY-MM-DD, inclusive).
    For named machines use get_machine_setup_time."""
    return _registry_tool("get_plant_setup_time", "setup time data", start_date, end_date, plant=True)


# --- one or several machines
@mcp.tool(annotations=READ_ONLY)
def get_machine_rejection(machine_id: str, start_date: str, end_date: str) -> str:
    """Rejected parts of one machine for a period (YYYY-MM-DD, inclusive), with a daily breakdown."""
    return _registry_tool("get_machine_rejection", "rejection data", start_date, end_date, machine_id)


@mcp.tool(annotations=READ_ONLY)
def get_machine_setup_time(machine_ids: List[str], start_date: str, end_date: str) -> str:
    """Recorded setup time (seconds) of the named machines for a period (YYYY-MM-DD, inclusive)."""
    return _registry_tool("get_machine_setup_time", "setup time data", start_date, end_date, plant=True,
                          machine_ids=machine_ids)


@mcp.tool(annotations=READ_ONLY)
def get_status_history(start_date: str, end_date: str, machine_ids: Machines = None) -> str:
    """Time spent running, idle, in alarm and offline in a PAST period (YYYY-MM-DD, inclusive), for the named machines
    or all machines. For the status right now use get_machine_status."""
    return _registry_tool("get_status_history", "status history", start_date, end_date, plant=True,
                          machine_ids=machine_ids)


@mcp.tool(annotations=READ_ONLY)
def investigate_machine_performance(machine_id: str, start_date: str, end_date: str) -> str:
    """Where one machine lost time and output in a period (YYYY-MM-DD, inclusive), e.g. why its OEE is low.
    Returns recorded evidence only."""
    return _registry_tool("investigate_machine_performance", "performance data", start_date, end_date, machine_id)


# --- comparing
@mcp.tool(annotations=READ_ONLY)
def compare_machine_analytics(start_date: str, end_date: str, machine_ids: Machines = None) -> str:
    """Compare two or more machines side by side on production, downtime, rejections and OEE for a period (YYYY-MM-DD,
    inclusive). Name every machine in one call; leave machine_ids empty only to compare all machines."""
    return _registry_tool("compare_machine_analytics", "data", start_date, end_date, plant=True,
                          machine_ids=machine_ids)


@mcp.tool(annotations=READ_ONLY)
def rank_machines_by_metric(
        metric: Literal["downtime", "production", "rejection", "rejection_rate", "availability", "performance",
                        "quality", "oee", "utilization", "effective_utilization", "capacity_utilization", "alarms",
                        "setup"],
        start_date: str, end_date: str, order: Literal["desc", "asc"] = "desc", limit: Optional[int] = None,
        machine_ids: Machines = None) -> str:
    """Rank machines by one metric for a period (YYYY-MM-DD, inclusive): highest/lowest, best/worst, top N.
    order 'desc' = highest first, 'asc' = lowest first. Set limit only when the user asks for a number (top 3)."""
    return _registry_tool("rank_machines_by_metric", "data to rank", start_date, end_date, plant=True,
                          machine_ids=machine_ids, metric=metric, order=order, limit=limit)


@mcp.tool(annotations=READ_ONLY)
def get_metric_trend(
        metric: Literal["production", "oee", "availability", "performance", "quality", "downtime", "rejection",
                        "setup"],
        start_date: str, end_date: str, granularity: Literal["day", "week", "month", "quarter", "year"] = "day",
        machine_ids: Machines = None, threshold: Optional[float] = None) -> str:
    """How one metric changes over time (YYYY-MM-DD, inclusive) per day, week, month, quarter or year, for the named
    machines or all machines. threshold: a value to compare each period with, e.g. 80 for 'OEE above 80%'."""
    return _registry_tool("get_metric_trend", "trend data", start_date, end_date, plant=True,
                          machine_ids=machine_ids, metric=metric, granularity=granularity, threshold=threshold)


@mcp.tool(annotations=READ_ONLY)
def get_shift_analytics(
        start_date: str, end_date: str, machine_id: Optional[str] = None,
        metric: Literal["oee", "availability", "performance", "quality", "downtime", "rejection",
                        "production"] = "oee") -> str:
    """One metric per shift for a period (YYYY-MM-DD, inclusive), for one machine. Leave machine_id empty for all
    machines combined per shift."""
    if machine_id:
        return _registry_tool("get_shift_analytics", "shift data", start_date, end_date, machine_id, metric=metric)
    err = _check_dates(start_date, end_date) or _scope(None)[1]
    if err:
        return json.dumps(err)
    # the backend itself limits scope "plant" to this user's machines
    args = {"start_date": start_date, "end_date": end_date, "metric": metric, "scope": "plant"}
    return _run(lambda: execute_tool("get_shift_analytics", args, user_id=_user_id()), "shift data", "any machine",
                f"from {start_date} to {end_date}")


# --- detailed OEE
@mcp.tool(annotations=READ_ONLY)
def get_part_wise_oee(machine_id: str, start_date: str, end_date: str, granularity: Granularity = "day",
                      product_id: Optional[str] = None, work_order_id: Optional[str] = None,
                      program: Optional[str] = None) -> str:
    """OEE of one machine per program, product and work order for a period (YYYY-MM-DD, inclusive), per day or shift."""
    return _registry_tool("get_part_wise_oee", "part-wise OEE data", start_date, end_date, machine_id,
                          granularity=granularity, product_id=product_id, work_order_id=work_order_id, program=program)


@mcp.tool(annotations=READ_ONLY)
def get_operator_wise_oee(machine_id: str, start_date: str, end_date: str, granularity: Granularity = "day",
                          operator_id: Optional[str] = None) -> str:
    """OEE of one machine per operator ID for a period (YYYY-MM-DD, inclusive), per day or shift."""
    return _registry_tool("get_operator_wise_oee", "operator-wise OEE data", start_date, end_date, machine_id,
                          granularity=granularity, operator_id=operator_id)


# --- orders
@mcp.tool(annotations=READ_ONLY)
def get_work_order_production(machine_id: str, start_date: str, end_date: str, granularity: Granularity = "day",
                              product_id: Optional[str] = None, work_order_id: Optional[str] = None,
                              operator_id: Optional[str] = None) -> str:
    """Production per product and work order as recorded by one machine for a period (YYYY-MM-DD, inclusive): times,
    cycle times, expected and actual quantity. For ERP order progress use get_production_order_progress."""
    return _registry_tool("get_work_order_production", "work order data", start_date, end_date, machine_id,
                          granularity=granularity, product_id=product_id, work_order_id=work_order_id,
                          operator_id=operator_id)


@mcp.tool(annotations=READ_ONLY)
def get_production_order_progress(
        order: Optional[str] = None, machine_ids: Machines = None, status: Optional[int] = None,
        latest: bool = False, tasks_only: bool = False, start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        date_basis: Optional[Literal["planned_date", "execution_start", "execution_finish"]] = None,
        limit: int = 50) -> str:
    """ERP production order tasks imported into FactoryDB. Rows are tasks, not order totals. Status 2 = completed,
    3 = aborted. A date range (YYYY-MM-DD) also needs date_basis. latest=true lists the most recently started first."""
    return _registry_tool("get_production_order_progress", "production order records", start_date, end_date,
                          plant=True, machine_ids=machine_ids, order=order, status=status, latest=latest,
                          tasks_only=tasks_only, date_basis=date_basis, limit=max(1, min(limit, 200)))


@mcp.tool(annotations=READ_ONLY)
def get_production_output(
        machine_ids: Machines = None, start_date: Optional[str] = None, end_date: Optional[str] = None,
        date_basis: Optional[Literal["planned_date", "execution_start", "execution_finish", "record_period"]] = None,
        status: Optional[int] = None, limit: int = 100) -> str:
    """Recorded production output quantities per execution record. Dates are YYYY-MM-DD and optional; leave date_basis
    empty unless the user names one."""
    return _registry_tool("get_production_output", "production output records", start_date, end_date, plant=True,
                          machine_ids=machine_ids, date_basis=date_basis, status=status,
                          limit=max(1, min(limit, 200)))


# --- data
@mcp.tool(annotations=READ_ONLY)
def get_data_coverage(machine_ids: Machines = None) -> str:
    """First and last recorded date of the named machines or all machines: how far back data goes, and which machines
    have no records."""
    return _registry_tool("get_data_coverage", "records", None, None, plant=True, machine_ids=machine_ids)


# ---------------------------------------------------------------- --auth mode (Option 3: web and mobile)
TOOLS = [list_machines, get_machine_status, get_oee, get_downtime, get_alarms, get_part_count,
         get_oee_analytics, get_downtime_analytics, get_rejection_analytics, get_production_summary,
         get_alarm_analytics, get_plant_setup_time, get_machine_rejection, get_machine_setup_time, get_status_history,
         investigate_machine_performance, compare_machine_analytics, rank_machines_by_metric, get_metric_trend,
         get_shift_analytics, get_part_wise_oee, get_operator_wise_oee, get_work_order_production,
         get_production_order_progress, get_production_output, get_data_coverage]
_AUTH_KEYS = ("FACTORY_MCP_DSN", "AUTH0_DOMAIN", "AUTH0_AUDIENCE", "FACTORY_MCP_USER_MAP")


class Auth0TokenVerifier:
    """Accepts only Auth0 access tokens (RS256 JWT) for our API: signature, issuer, audience and expiry checked."""

    def __init__(self, domain: str, audience: str):
        import jwt
        self._jwt = jwt
        self.issuer = f"https://{domain}/"
        self.audience = audience
        self._jwks = jwt.PyJWKClient(f"https://{domain}/.well-known/jwks.json", cache_keys=True)

    def _decode(self, token: str) -> Dict[str, Any]:
        key = self._jwks.get_signing_key_from_jwt(token).key
        return self._jwt.decode(token, key, algorithms=["RS256"], audience=self.audience, issuer=self.issuer,
                                options={"require": ["exp", "iss", "aud", "sub"]})

    async def verify_token(self, token: str):
        import anyio
        from mcp.server.auth.provider import AccessToken
        try:
            claims = await anyio.to_thread.run_sync(self._decode, token)
        except Exception as exc:                       # bad, expired or foreign token -> 401
            logging.getLogger(__name__).warning("token rejected: %s: %s", type(exc).__name__, exc)
            return None
        return AccessToken(token=token, client_id=str(claims.get("azp") or claims.get("client_id") or ""),
                           scopes=str(claims.get("scope") or "").split(), expires_at=int(claims["exp"]),
                           subject=str(claims["sub"]), claims=claims)


def _load_auth_config() -> Dict[str, str]:
    """mcp_server/.env values for --auth. Exits (never starts) when anything is missing or still a placeholder."""
    cfg = {k: (os.environ.get(k) or "").strip() for k in _AUTH_KEYS}
    bad = [k for k, v in cfg.items() if not v or "<" in v]
    if bad:
        sys.exit(f"--auth refused to start: set {', '.join(bad)} in mcp_server/.env (no placeholders).")
    if "mfgai_reader" not in cfg["FACTORY_MCP_DSN"]:
        sys.exit("--auth refused to start: FACTORY_MCP_DSN must use the read-only mfgai_reader login.")
    try:
        user_map = json.loads(cfg["FACTORY_MCP_USER_MAP"])
        assert isinstance(user_map, dict) and user_map and all(isinstance(v, str) for v in user_map.values())
    except Exception:
        sys.exit('--auth refused to start: FACTORY_MCP_USER_MAP must be JSON like {"auth0|abc123": "factory"}.')
    cfg["_user_map"] = user_map
    return cfg


def _run_auth(public_url: str, port: int) -> None:
    global _AUTH_USER_MAP
    from urllib.parse import urlsplit
    from mcp.server.auth.settings import AuthSettings
    from mcp.server.transport_security import TransportSecuritySettings

    url = urlsplit(public_url)
    if url.scheme != "https" or not url.hostname or url.port not in (None, 443):
        sys.exit("--auth needs --public-url https://<host> (HTTPS on port 443).")
    cfg = _load_auth_config()
    _AUTH_USER_MAP = cfg["_user_map"]

    server = MCPServer(
        name="FactoryDB", instructions=INSTRUCTIONS, version="0.2.0",
        token_verifier=Auth0TokenVerifier(cfg["AUTH0_DOMAIN"], cfg["AUTH0_AUDIENCE"]),
        auth=AuthSettings(issuer_url=f"https://{cfg['AUTH0_DOMAIN']}/",
                          resource_server_url=f"https://{url.hostname}/mcp",
                          validate_token_resource=False))  # Auth0Verifier checks aud = AUTH0_AUDIENCE itself
    for fn in TOOLS:
        server.add_tool(fn, annotations=READ_ONLY)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[url.hostname, f"{url.hostname}:443", f"127.0.0.1:{port}", f"localhost:{port}"],
        allowed_origins=[f"https://{url.hostname}", "https://claude.ai", "https://chatgpt.com"])
    print(f"FactoryDB MCP (auth) on http://127.0.0.1:{port}/mcp, public {public_url.rstrip('/')}/mcp, "
          f"{len(_AUTH_USER_MAP)} allowed user(s), read-only DB login.", file=sys.stderr)
    server.run("streamable-http", host="127.0.0.1", port=port, transport_security=security)


# ---------------------------------------------------------------- entry point
def main() -> None:
    ap = argparse.ArgumentParser(description="FactoryDB MCP server")
    ap.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--auth", action="store_true", help="require Auth0 login and use the read-only DB (needs --http)")
    ap.add_argument("--public-url", help="public HTTPS address of the tunnel, e.g. https://abc.trycloudflare.com")
    a = ap.parse_args()
    if a.auth:
        if not a.http or not a.public_url:
            sys.exit("--auth needs --http and --public-url.")
        _run_auth(a.public_url, a.port)            # always binds 127.0.0.1; the tunnel is the only way in
    elif a.http:
        if a.host not in ("127.0.0.1", "localhost", "::1"):
            # without --auth anyone who can reach the port can read the factory data
            sys.exit("--http without --auth has no login, so it only listens on this computer. Use --auth to share it.")
        mcp.run("streamable-http", host=a.host, port=a.port)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
