"""
function_schemas.py — single source of truth for every backend analytics
function the LLM router (llm/router.py) and the orchestrator
(llm/assistant.py) are allowed to see.

Each entry's "intent" is a short, stable label returned by the router
alongside the chosen function - it exists so the router never needs a
second, separately-maintained intent->function mapping file. Each
entry's "short_description" is the compact, prompt-ready blurb the
router prints for that function - it exists so router.py never needs a
hardcoded per-function description table either. "metric" and "scope"
are the metric family (oee/downtime/rejection/production/maintenance/
comparison) and data scope (machine/plant/comparison) assistant.py's
console logging and response-prompt selection use - they exist so
assistant.py never needs its own function->metric/function->scope
tables either. "parameters"."required" is likewise the only place a
function's required arguments are listed - assistant.py's REQUIRED_PARAMS
is derived from it, not hand-maintained. Adding, renaming, or changing a
function here automatically changes what the router can see, how it's
described and called, and how assistant.py logs/prompts for it; nothing
about the router's or assistant's prompt-building CODE needs to change.
"""

_DAY_OR_SHIFT = {"type": "string", "description": "day (default) | shift - one row per production day or per configured shift"}

FUNCTION_SCHEMAS = [
    {
        "name": "get_part_wise_oee",
        "intent": "part_wise_oee",
        "metric": "oee",
        "scope": "machine",
        "short_description": "One machine's OEE per part / product / program / work order (FactoryDB part-wise OEE), per day or per shift.",
        "description": "FactoryDB part-wise OEE (OEE report, Oee Type 'Part count wise') for ONE machine: availability, performance, quality and OEE per program, product (N1) and work order (N2) recorded by the machine.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "granularity": _DAY_OR_SHIFT,
                "product_id": {"type": ["string", "null"], "description": "Only this product / part ID (N1), when the user names one"},
                "work_order_id": {"type": ["string", "null"], "description": "Only this work order ID (N2), when the user names one"},
                "program": {"type": ["string", "null"], "description": "Only this NC program, when the user names one"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_operator_wise_oee",
        "intent": "operator_wise_oee",
        "metric": "oee",
        "scope": "machine",
        "short_description": "One machine's OEE per operator (FactoryDB operator-wise OEE), per day or per shift.",
        "description": "FactoryDB operator-wise OEE (OEE report, Oee Type 'Operator wise') for ONE machine: OEE per shift, operator ID and program; per day each operator's plain average.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "granularity": _DAY_OR_SHIFT,
                "operator_id": {"type": ["string", "null"], "description": "Only this operator ID, when the user names one"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_work_order_production",
        "intent": "work_order_production",
        "metric": "production",
        "scope": "machine",
        "short_description": "One machine's production per work order / product as recorded by the machine (FactoryDB Work Order report), per day or per shift. Not ERP orders.",
        "description": "FactoryDB Work Order report for ONE machine: per product (N1) and work order (N2) recorded in the machine history - start/end, power/operation/downtime, load-unload and setting time, std and actual cycle time, expected and actual quantity, achievement rate. ERP production-order progress is get_production_order_progress.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "granularity": _DAY_OR_SHIFT,
                "product_id": {"type": ["string", "null"], "description": "Only this product / part ID (N1), when the user names one"},
                "work_order_id": {"type": ["string", "null"], "description": "Only this work order ID (N2), when the user names one"},
                "operator_id": {"type": ["string", "null"], "description": "Only this operator ID, when the user names one"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_shift_analytics",
        "intent": "shift_analytics",
        "metric": "oee",
        "scope": "machine",
        "short_description": "One machine's OEE/availability/performance/quality, downtime or rejection per configured shift (which shift is best/worst).",
        "description": "Shift-wise analytics for ONE machine over a date range, calculated by FactoryDB over each configured shift window.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "metric":     {"type": "string", "description": "oee | availability | performance | quality | downtime | rejection | production"},
                "scope":      {"type": ["string", "null"], "description": "Set by the application to \"plant\" for a plant-wide shift question (all authorized machines, combined per shift); never set it yourself."}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "investigate_machine_performance",
        "intent": "machine_performance_investigation",
        "metric": "oee",
        "scope": "machine",
        "short_description": "One machine's complete performance picture and loss investigation: OEE components, running/idle/alarm/offline time, downtime reasons, setup, alarms and rejection. Use for why/cause/losses/overall-performance questions.",
        "description": "Investigate where time and output were lost for one machine and period (why is OEE low, what causes production losses, complete manufacturing performance). Returns recorded evidence only.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_machine_alarm_history",
        "intent": "machine_alarm_history",
        "metric": "alarm",
        "scope": "machine",
        "short_description": "Historical alarm episodes for one machine and date range.",
        "description": "Retrieve FactoryDB-backed historical alarm episodes. This is not current active-alarm status; use get_current_machine_status for active alarms.",
        "parameters": {"type": "object", "properties": {
            "machine_id": {"type": "string"}, "start_date": {"type": "string"}, "end_date": {"type": "string"}},
            "required": ["machine_id", "start_date", "end_date"]}
    },
    {
        "name": "get_status_history",
        "intent": "status_history",
        "metric": "status_history",
        "scope": "machine_or_plant",
        "short_description": "Past machine status: how long machines were running, idle, in alarm or offline over a past period.",
        "description": "Use when the user asks for the status/state of one or more machines (or the plant) for a PAST period or day - e.g. \"yesterday's status of HMC-2\", \"status of all machines last week\". Returns time in each state (running, idle, alarm, offline) per machine. For the status right now use get_current_machine_status.",
        "parameters": {"type": "object", "properties": {
            "machine_id": {"type": ["string", "null"], "description": "One named machine."},
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "All named machines, or omit for every machine the user may access."},
            "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "End date YYYY-MM-DD"}},
            "required": ["start_date", "end_date"]}
    },
    {
        "name": "get_current_machine_status",
        "intent": "current_machine_status",
        "metric": "status",
        "scope": "machine",
        "short_description": "Current machine state from the configured FactoryDB status source; no date range.",
        "description": "Read current status for one or more explicitly named machines. For a plant-wide request, omit machine_ids; the server will restrict the request to the authenticated user's authorized machines. Do not use for historical downtime or alarm history.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": ["string", "null"], "description": "One named machine."},
                "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "All named machines, or omit for an authorized-scope current-state request."},
                "only_stopped": {"type": "boolean", "default": False, "description": "True only for which-machines-currently-stopped/downtime questions."},
                "only_running": {"type": "boolean", "default": False, "description": "True only when the user asks specifically which machines are currently running."},
                "only_alarms": {"type": "boolean", "default": False, "description": "True only for current active alarm requests; never for alarm history."},
                "states": {"type": ["array", "null"], "items": {"type": "string", "enum": ["WORKING", "IDLE", "ALARM", "OFFLINE"]}, "description": "Only machines currently in these states, e.g. [\"ALARM\", \"OFFLINE\"] for 'which machines are in alarm or offline'."}
            },
            "required": []
        }
    },
    {
        "name": "calculate_oee",
        "intent": "machine_oee",
        "metric": "oee",
        "scope": "machine",
        "short_description": "Machine-specific OEE (also covers Availability, Performance, or Quality alone for one machine - same function).",
        "description": "Calculate OEE (Overall Equipment Effectiveness) for a specific machine. Returns availability, performance, quality, and OEE %.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string", "description": "Exact machine ID from the authenticated FactoryDB machine registry"},
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "requested_metric": {"type": "string", "description": "Optional display metric when the user asks only for availability, performance, or quality"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_oee_analytics",
        "intent": "plant_oee",
        "metric": "oee",
        "scope": "plant",
        "short_description": "Plant-wide OEE (also covers Availability, Performance, or Quality alone plant-wide - same function).",
        "description": "Calculate plant-wide OEE (Overall Equipment Effectiveness) for ALL machines within a date range. Returns availability, performance, quality, and OEE %.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "requested_metric": {"type": "string", "description": "Optional display metric when the user asks only for availability, performance, or quality"}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_downtime_analytics",
        "intent": "plant_downtime",
        "metric": "downtime",
        "scope": "plant",
        "short_description": "Plant-wide downtime.",
        "description": "Get downtime analytics for ALL machines (plant-wide) within a date range.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_machine_downtime",
        "intent": "machine_downtime",
        "metric": "downtime",
        "scope": "machine",
        "short_description": "Machine-specific downtime.",
        "description": "Get detailed downtime for a SPECIFIC machine including breakdown by reason.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "get_rejection_analytics",
        "intent": "plant_rejection",
        "metric": "rejection",
        "scope": "plant",
        "short_description": "Plant-wide rejection/scrap.",
        "description": "Get rejection analytics for ALL machines (plant-wide) within a date range.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_machine_rejection",
        "intent": "machine_rejection",
        "metric": "rejection",
        "scope": "machine",
        "short_description": "Machine-specific rejection/scrap.",
        "description": "Get detailed rejection data for a SPECIFIC machine with daily breakdown.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "compare_machine_analytics",
        "intent": "machine_comparison",
        "metric": "comparison",
        "scope": "comparison",
        "short_description": "Compare 2 or more machines side-by-side, or every machine plant-wide.",
        "description": (
            "Compare any number of machines side-by-side on production, downtime, rejection, and OEE - "
            "2 machines, 3, 5, or every machine in the plant. Never split a multi-machine comparison into "
            "several two-machine calls."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "machine_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Every machine ID the user named, in the order they said them - never drop any of "
                        "them, however many there are. Omit entirely (null) ONLY for 'compare all machines'/"
                        "'compare every machine'/'compare all available machines' - never enumerate the "
                        "whole machine list yourself for that case."
                    ),
                },
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_production_summary",
        "intent": "plant_production",
        "metric": "production",
        "scope": "plant",
        "short_description": "Production summary using the FactoryDB Production-screen calculation by default.",
        "description": "Get production summary for the requested authorized scope and date range. Default to production_screen (FactoryDB Production screen). Use reporting only when the user explicitly asks for the reporting/OEE production calculation.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"},
                "calculation_method": {"type": "string", "enum": ["reporting", "production_screen"], "default": "production_screen", "description": "Defaults to the FactoryDB Production screen; use reporting only if explicitly requested."},
                "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Optional explicitly selected machine IDs; every machine is validated and authorized server-side. Omit for all machines in the user's authorized scope."}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_plant_production_summary",
        "intent": "plant_production",
        "metric": "production",
        "scope": "plant",
        "short_description": "Alias of get_production_summary; defaults to the FactoryDB Production screen.",
        "description": "Alias for get_production_summary. Default to the FactoryDB Production screen. Use reporting only if the user explicitly requests the reporting/OEE production calculation.",
        "parameters": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"},
                "calculation_method": {"type": "string", "enum": ["reporting", "production_screen"], "default": "production_screen", "description": "Defaults to the FactoryDB Production screen; use reporting only if explicitly requested."},
                "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Optional explicitly selected machine IDs; every machine is validated and authorized server-side. Omit for all machines in the user's authorized scope."}
            },
            "required": ["start_date", "end_date"]
        }
    },
    {
        "name": "get_machine_production_summary",
        "intent": "machine_production",
        "metric": "production",
        "scope": "machine",
        "short_description": "Machine production summary using the FactoryDB Production-screen calculation by default.",
        "description": "Get machine production for a date range. Default to production_screen (FactoryDB Production screen). Use reporting only when the user explicitly asks for the reporting/OEE production calculation.",
        "parameters": {
            "type": "object",
            "properties": {
                "machine_id": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date":   {"type": "string"},
                "calculation_method": {"type": "string", "enum": ["reporting", "production_screen"], "default": "production_screen", "description": "Defaults to the FactoryDB Production screen; use reporting only if explicitly requested."}
            },
            "required": ["machine_id", "start_date", "end_date"]
        }
    },
    {
        "name": "rank_machines_by_metric",
        "intent": "machine_ranking",
        "metric": "ranking",
        "scope": "ranking",
        "short_description": (
            "Rank machines by ONE metric to answer 'which machine has the highest/lowest <metric>', "
            "'top N machines by <metric>', or a contextual ranking such as 'which of them is highest'. "
            "Without backward-reference context, the ranking is plant-wide; with valid contextual machine_ids, "
            "the backend ranks only that subset."
        ),
        "description": (
            "Rank machines by a single metric (downtime, production, rejection, availability, performance, "
            "quality, or oee) and return them sorted. Use this instead of compare_machine_analytics when the "
            "user asks which machine is highest/lowest/best/worst on a metric, asks for a top-N list, or asks "
            "a contextual ranking of a previously established machine set. For an independent ranking, machine_ids "
            "is null/omitted (plant-wide, subject to authorization). For a contextual ranking, machine_ids contains "
            "only the previously established machines supplied by the Router. Never invent or expand that list."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "description": "One of: downtime, production, rejection (rejected quantity), rejection_rate (rejected / produced %, when the user asks for a rate or percentage), availability, performance, quality, oee, utilization, effective_utilization, capacity_utilization (FactoryDB utilisation %), alarms (alarm notification records), setup (setup minutes)",
                },
                "order": {
                    "type": "string",
                    "description": "'desc' for highest/best/most (default), 'asc' for lowest/worst/least",
                },
                "limit": {
                    "type": "integer",
                    "description": "Only set when the user asks for a specific count, e.g. 'top 3' -> 3. Otherwise null.",
                },
                "start_date": {"type": "string", "description": "Start date YYYY-MM-DD"},
                "end_date":   {"type": "string", "description": "End date YYYY-MM-DD"},
                "machine_ids": {
                    "type": ["array", "null"],
                    "description": "Optional contextual subset supplied by the Router; null means plant-wide. Use only when the current request refers back to a previously established machine set.",
                    "items": {"type": "string"}
                },
                "rank_requests": {
                    "type": ["array", "null"],
                    "description": "Optional arbitrary rank positions requested by the user, e.g. second highest or third lowest.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "order": {"type": "string", "description": "desc for highest, asc for lowest"},
                            "position": {"type": "integer", "description": "1-based rank position"}
                        },
                        "required": ["order", "position"]
                    }
                }
            },
            "required": ["metric"]
        }
    },
    {
        "name": "get_machine_setup_time",
        "intent": "setup_time",
        "metric": "setup",
        "scope": "machine_or_authorized_scope",
        "short_description": "FactoryDB-recorded setup duration over a historical period.",
        "description": "Use only for setup duration. Returns recorded setup seconds using FactoryDB's verified status 12 and downtime code 2 rule. It does not claim setup-event counts for unsupported history types or planned setup duration.",
        "parameters": {"type": "object", "properties": {
            "machine_id": {"type": ["string", "null"], "description": "One explicitly requested machine; omit for authorized scope."},
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Internal server-authorized scope or explicitly requested machines."},
            "start_date": {"type": "string"}, "end_date": {"type": "string"}},
            "required": ["start_date", "end_date"]}
    },
    {
        "name": "get_plant_setup_time",
        "intent": "plant_setup_time",
        "metric": "setup",
        "scope": "plant",
        "short_description": "Plant-wide FactoryDB-recorded setup duration over a historical period.",
        "description": "Use for setup time of the whole plant (every machine the user may see) when no machine is named. Same FactoryDB setup-time rule as get_machine_setup_time.",
        "parameters": {"type": "object", "properties": {
            "start_date": {"type": "string"}, "end_date": {"type": "string"}},
            "required": ["start_date", "end_date"]}
    },
    {
        "name": "get_alarm_analytics",
        "intent": "plant_alarm_history",
        "metric": "alarm",
        "scope": "plant",
        "short_description": "Plant-wide alarm history: alarm records per machine and the most frequent alarm codes.",
        "description": "Use for alarm history of the whole plant (every machine the user may see) when no machine is named: total alarm records, the machines with the most alarms and the most frequent alarm codes over a period. For one machine use get_machine_alarm_history.",
        "parameters": {"type": "object", "properties": {
            "start_date": {"type": "string"}, "end_date": {"type": "string"}},
            "required": ["start_date", "end_date"]}
    },
    {
        "name": "get_production_order_progress",
        "intent": "production_orders_or_tasks",
        "metric": "erp_orders",
        "scope": "authorized_machines",
        "short_description": "Read available FactoryDB-imported production order and execution task rows.",
        "description": "Use for FactoryDB-imported ERP task rows. Results remain task-level; no verified order-level quantity aggregation exists. Results are restricted to the authenticated user's authorized machines. Date filters require date_basis: planned_date uses sctplandate, execution_start uses sctstartexecution, and execution_finish uses sctfinishexecution. Status 2 is COMPLETED and status 3 is ABORTED. Do not treat readtimesatmp (ERP import time) or closedtimestamp (row closure time) as ERP order creation. Creation-date requests fail closed. latest tasks use verified execution start order.",
        "parameters": {"type": "object", "properties": {
            "order": {"type": ["string", "null"], "description": "Optional production order identifier."},
            "status": {"type": ["integer", "null"], "description": "Optional FactoryDB task status filter."},
            "tasks_only": {"type": "boolean", "default": False, "description": "List execution records and work centres without joining ERP order input metadata."},
            "latest": {"type": "boolean", "default": False, "description": "True only when the user requires chronologically newest records."},
            "start_date": {"type": ["string", "null"], "description": "Inclusive YYYY-MM-DD lower bound for the selected planned/execution date axis."},
            "end_date": {"type": ["string", "null"], "description": "Inclusive YYYY-MM-DD upper bound for the selected planned/execution date axis."},
            "date_basis": {"type": ["string", "null"], "enum": ["planned_date", "execution_start", "execution_finish", "order_created", None], "description": "Required with a date range. order_created is explicitly unavailable and fails closed."},
            "limit": {"type": "integer", "default": 50},
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Internal server-authorized scope or explicitly named machines."}},
            "required": []}
    },
    {
        "name": "get_production_output",
        "intent": "production_output",
        "metric": "production_output",
        "scope": "authorized_machines",
        "short_description": "Read FactoryDB production-output and rejection records.",
        "description": "Use for recorded execution output quantities or production-output records, not imported ERP order headers. Uses only productionoutfile joined to workcentre by sctworkcentercode=code. Results are restricted server-side to the authenticated user's authorized machines. A date filter uses the explicitly named axis (planned_date, execution_start, execution_finish); when the user names none, use record_period (execution start, else finish, else planned date) - never ask which axis. No planned order quantities or order-created timestamps are available.",
        "parameters": {"type": "object", "properties": {
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"},
                             "description": "Explicit machine selection; otherwise use only the server-authorized machine scope."},
            "start_date": {"type": ["string", "null"], "description": "Inclusive YYYY-MM-DD lower date bound."},
            "end_date": {"type": ["string", "null"], "description": "Inclusive YYYY-MM-DD upper date bound."},
            "date_basis": {"type": ["string", "null"], "enum": ["planned_date", "execution_start", "execution_finish", "record_period", None],
                           "description": "Optional. Omit unless the user names a date axis; the default is record_period."},
            "status": {"type": ["integer", "null"], "description": "Optional verified FactoryDB execution status code 0-4."},
            "limit": {"type": "integer", "default": 100}},
            "required": []}
    }
    ,
    {
        "name": "get_metric_trend",
        "intent": "metric_trend",
        "metric": "trend",
        "scope": "machine",
        "short_description": "One metric per day/week/month/quarter/year for one or more machines (trends, best/worst period, median, rises and falls, periods above a threshold).",
        "description": "Use when the user asks how a metric changes over time or compares periods: daily/weekly/monthly/quarterly/yearly values, busiest or best/worst day/week/month, median daily value, largest increase or decline, periods above/below a value, missing periods. Metrics: production, oee, availability, performance, quality, downtime, rejection, setup.",
        "parameters": {"type": "object", "properties": {
            "metric": {"type": "string", "enum": ["production", "oee", "availability", "performance", "quality", "downtime", "rejection", "setup"]},
            "granularity": {"type": "string", "enum": ["day", "week", "month", "quarter", "year"], "default": "day"},
            "machine_id": {"type": ["string", "null"], "description": "One machine."},
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Several named machines."},
            "threshold": {"type": ["number", "null"], "description": "Optional value the question compares periods against, e.g. 80 for 'OEE above 80%'."},
            "start_date": {"type": "string"}, "end_date": {"type": "string"}},
            "required": ["metric", "start_date", "end_date"]}
    }
    ,
    {
        "name": "get_data_coverage",
        "intent": "data_coverage",
        "metric": "coverage",
        "scope": "authorized_machines",
        "short_description": "First and last recorded dates per machine; which machines have records at all.",
        "description": "Use for questions about recorded history coverage: first/earliest and last/latest recorded date, how far back data goes, which machines have records or none. Not for production, OEE or downtime values.",
        "parameters": {"type": "object", "properties": {
            "machine_ids": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Named machines; otherwise all authorized machines."}},
            "required": []}
    }
]
