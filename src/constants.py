"""
constants.py — Shared constants used across multiple modules.

Centralizes small values (regex patterns, etc.) that were previously
duplicated verbatim in several files, so there is a single place to
update them.
"""

# Matches an ISO date like "2026-04-01".
ISO_DATE_PATTERN = r"\b(\d{4}-\d{2}-\d{2})\b"


# NON-MACHINE ENTITIES
# Common IT/office nouns that are superficially "machine-shaped" (a
# noun that could take a possessive "the ___ is down") but are never a
# manufacturing machine in this product's domain. This is a single
# source of truth used in two places:
#   - llm/router.py: told to the routing LLM directly, so a query like
#     "why was the server down" is classified OUT_OF_SCOPE instead of
#     being forced into a manufacturing FUNCTION_CALL.
#   - llm/function_selector.py: used as a deterministic guard so these
#     words are never extracted as a fallback "machine name" candidate
#     even if some other code path tries to.
# This is deliberately NOT exhaustive/closed-world - it only needs to
# cover the common cases well enough that neither the LLM prompt nor
# the fallback-span extractor mistakes them for machine references.
NON_MACHINE_ENTITIES = {
    "server", "servers", "database", "databases", "api", "apis",
    "application", "applications", "app", "apps", "website", "websites",
    "internet", "network", "networks", "laptop", "laptops", "computer",
    "computers", "printer", "printers", "wifi", "vpn", "router",
    "software", "hardware", "email", "cloud", "system", "systems",
}


# Display-only argument set by the authorization step when a request covers every machine the user may
# access; reports use it to say "whole plant (N machines)" instead of listing each machine name.
ALL_AUTHORIZED_MACHINES_KEY = "all_authorized_machines"

# SCOPE SELECTION (machine-wise vs plant-wide)
# Single source of truth for every "machine-wise vs plant-wide" style
# clarification the assistant can ask about.
# This used to be duplicated across three places (llm/assistant.py,
# llm/ambiguity.py, dashboard/ui.py), which could silently drift out of
# sync — e.g. a selection_type produced by the backend that had no
# corresponding entry in the dashboard's button map. When that happened,
# the dashboard would ask the question but render no buttons and no
# fallback text, leaving the user at a dead end.
# Any new "machine-wise vs plant-wide" analysis type should be added ONLY
# here; llm/assistant.py, llm/ambiguity.py, and dashboard/ui.py all derive
# their lookup tables from this dict, so it is impossible for one of them
# to fall out of sync with the others.
SCOPE_ANALYSIS_TYPES = {
    "oee": {
        "label": "OEE",
        "machine_function": "calculate_oee",
        "plant_function": "get_oee_analytics",
        "machine_option": "OEE for a Specific Machine",
        "plant_option": "Plant-wide OEE",
    },
    "downtime": {
        "label": "Downtime",
        "machine_function": "get_machine_downtime",
        "plant_function": "get_downtime_analytics",
        "machine_option": "Machine-wise Downtime",
        "plant_option": "Plant-wide Downtime",
    },
    "rejection": {
        "label": "Rejection",
        "machine_function": "get_machine_rejection",
        "plant_function": "get_rejection_analytics",
        "machine_option": "Machine-wise Rejection",
        "plant_option": "Plant-wide Rejection",
    },
    "production": {
        "label": "Production",
        "machine_function": "get_machine_production_summary",
        "plant_function": "get_production_summary",
        "machine_option": "Machine-wise Production",
        "plant_option": "Plant-wide Production",
    },
    "alarm": {
        "label": "Alarm History",
        "machine_function": "get_machine_alarm_history",
        "plant_function": "get_alarm_analytics",
        "machine_option": "Machine-wise Alarm History",
        "plant_option": "Plant-wide Alarm History",
    },
    "setup": {
        "label": "Setup Time",
        "machine_function": "get_machine_setup_time",
        "plant_function": "get_plant_setup_time",
        "machine_option": "Machine-wise Setup Time",
        "plant_option": "Plant-wide Setup Time",
    },
}


def scope_options(selection_type):
    """
    Return (machine_option_label, plant_option_label) text for a given
    selection_type, always falling back to generic, always-non-empty
    labels even if selection_type is unrecognized. This guarantees any
    caller building a clarification prompt always has plain-text option
    labels available, regardless of whether the UI layer's button
    rendering succeeds.
    """
    entry = SCOPE_ANALYSIS_TYPES.get(selection_type)
    if entry:
        return entry["machine_option"], entry["plant_option"]
    return "Machine-wise Analysis", "Plant-wide Analysis"
