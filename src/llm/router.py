"""
router.py — the single LLM-based routing engine.

This module owns EVERY routing decision that used to be scattered across
hardcoded keyword/regex rules in function_selector.py:
  - is this manufacturing analytics, small talk, out-of-scope, or gibberish?
  - which ONE backend function (from function_schemas.py) answers it?
  - what argument values did the user actually state?
  - is the request too ambiguous (e.g. two analytics types at once, or
    one metric for two machines with no explicit compare) to confidently
    pick a single function?

It makes exactly ONE LLM call per query and returns a plain dict. It NEVER
executes a backend function, never normalizes/validates arguments (that
remains the job of the existing machine_resolver, date_resolver, and
validators, which run after this module returns), and never generates any
user-facing response text - not even for small talk/gibberish/out-of-scope
routes. This module only classifies; llm/assistant.py makes a separate,
lightweight LLM call to turn a non-manufacturing route_type into an actual
reply (see generate_conversational_response there).

A single user request always resolves to ONE analytical operation or a
conversational clarification - never more than one backend function call.
Two metrics in the same message ("downtime and OEE of HMC-2") is always
CLARIFICATION (reason "multiple_analytics_requested"), asking the user to
pick one; this router never returns more than one function/call to run.

function_schemas.py is the only place that describes available functions;
this module reads it, so changing that file automatically changes what
the router can select without touching any code here.

PROMPT DESIGN (triage-first)
-----------------------------
The prompt is deliberately ordered so the model decides route_type
(GREETING/GENERAL_CHAT/OUT_OF_SCOPE/GIBBERISH/CLARIFICATION/FUNCTION_CALL)
BEFORE it ever sees the backend function list - small talk and greetings
are resolved by a short example block near the top, so the model never
has to weigh "hi" against 12 analytics functions to answer it. Examples
teach the routing decision instead of long paragraphs.

FUNCTION_CALL requires a real metric AND manufacturing context - not
just words like "recommendation"/"analysis"/"summary"/"report" alone.
"Recommend a movie" is OUT_OF_SCOPE; "any recommendation for a named machine" names
context (a machine) but no real metric, so it's CLARIFICATION; only
"OEE for a named machine" names both and is a FUNCTION_CALL.

Every function description in the prompt comes directly from
FUNCTION_SCHEMAS' "intent" and "short_description" fields - there is no
separate table in this file. Editing function_schemas.py (adding a
function, renaming one, rewording a description) changes the router's
prompt automatically; nothing here needs to change.

INTENT IS DERIVED, NEVER ASKED FOR OR TRUSTED
-----------------------------------------------
The prompt no longer asks the model to output an "intent" field at all -
route_query() derives it in code once route_type/function are known
(from the chosen function's own schema entry, or a fixed route_type map
for non-function routes). This makes a hallucinated label like
"multi_analytics" structurally impossible, and it also means the model
never has to generate that token in its completion - one fewer thing to
get wrong, one fewer thing to wait on.
"""

import json
import re
import logging

from llm.llm_handler import ask_llm, DEFAULT_OPTIONS
from llm.function_schemas import FUNCTION_SCHEMAS
from constants import NON_MACHINE_ENTITIES

logger = logging.getLogger(__name__)

QUERY_CLASSES = {
    "MANUFACTURING_ANALYTICS",
    "SYSTEM_INTERACTION",
    "OUT_OF_SCOPE",
}

ROUTE_TYPES = {
    "FUNCTION_CALL",
    "GREETING",
    "GENERAL_CHAT",
    "OUT_OF_SCOPE",
    "GIBBERISH",
    "CLARIFICATION",
}

# CLARIFICATION reasons for which route_query() preserves the model's
# own "function"/"arguments" alongside the clarification (instead of
# forcing them to None/{} like every other CLARIFICATION). Only
# "multiple_machines_single_operation" needs this: the router already
# knows which single-machine function the metric maps to and which
# machines were named, and downstream (llm/assistant.py) needs both to
# ask "one machine at a time, or compare both?" without re-parsing the
# raw query text itself (see section 6 of the master fix).
_CLARIFICATION_REASONS_WITH_PAYLOAD = {"multiple_machines_single_operation"}

_VALID_FUNCTIONS = {schema["name"] for schema in FUNCTION_SCHEMAS}

# Closed intent vocabulary. Every manufacturing intent here is exactly
# the "intent" value already declared on the matching entry in
# function_schemas.py - there is no separate list to keep in sync.
_FUNCTION_INTENTS = {schema["name"]: schema["intent"] for schema in FUNCTION_SCHEMAS}

# The only non-function intents the router may ever report. route_type
# maps 1:1 onto one of these - never the model's own free-text guess.
_ROUTE_TYPE_INTENT = {
    "GREETING": "greeting",
    "GENERAL_CHAT": "general_chat",
    "OUT_OF_SCOPE": "out_of_scope",
    "GIBBERISH": "gibberish",
    "CLARIFICATION": "clarification",
}

_CLASSIFIER_PROMPT_TEMPLATE = """Classify the user's message into exactly one top-level category.

Categories:
MANUFACTURING_ANALYTICS = requests to analyze manufacturing/factory production data, including OEE, availability, performance, quality, downtime, rejection/scrap, production output, machine comparison, machine status, maintenance, servicing, or preventive measures for plant equipment/machines.
SYSTEM_INTERACTION = greetings, thanks, farewells, acknowledgements, or questions about using this manufacturing analytics assistant, its capabilities, supported analyses, examples, help, or limitations.
OUT_OF_SCOPE = anything else, including requests about programming/coding, general knowledge, entertainment, companies/creators/inventors/technology behind the assistant, weather, politics, sports, finance, medical/personal advice, or non-manufacturing IT/office systems.

The classification is the first gate. Do not choose functions. Do not extract parameters. Do not resolve machines. Do not ask clarifying questions.

History: {history}
User: {query}

JSON shape:
{{"query_class": "MANUFACTURING_ANALYTICS|SYSTEM_INTERACTION|OUT_OF_SCOPE", "confidence": 0.0}}"""


def _safe_classification(reason: str) -> dict:
    """
    Fail closed for the first gate. If the classifier cannot provide a
    trusted top-level class, do not enter the manufacturing pipeline.
    """
    return {
        "query_class": "OUT_OF_SCOPE",
        "intent": "out_of_scope",
        "conversational_intent": "out_of_scope",
        "confidence": 0.0,
        "reason": reason,
    }


def _classification_from_route_type(route_type: str | None) -> str | None:
    """
    Compatibility for older tests/mocks that return the historical
    route_type shape. Runtime classifier prompts ask for query_class.
    """
    if route_type == "FUNCTION_CALL" or route_type == "CLARIFICATION":
        return "MANUFACTURING_ANALYTICS"
    if route_type in ("GREETING", "GENERAL_CHAT"):
        return "SYSTEM_INTERACTION"
    if route_type in ("OUT_OF_SCOPE", "GIBBERISH"):
        return "OUT_OF_SCOPE"
    return None


def classify_query(user_query: str, chat_history=None) -> dict:
    """
    First-gate query classifier.

    This function makes no manufacturing decision beyond the coarse
    category. It never sees function schemas, never returns a backend
    function, never extracts parameters, and never performs machine/date
    resolution or validation.
    """
    prompt = _CLASSIFIER_PROMPT_TEMPLATE.format(
        history=_format_history(chat_history),
        query=user_query,
    )

    try:
        response = ask_llm(prompt, label="Classifier")
    except Exception:
        return _safe_classification("classifier_unavailable")

    cleaned = response.replace("```json", "").replace("```", "").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return _safe_classification("unparseable_response")

    try:
        parsed = json.loads(match.group())
    except (ValueError, TypeError):
        return _safe_classification("unparseable_response")

    if not isinstance(parsed, dict):
        return _safe_classification("malformed_response")

    query_class = parsed.get("query_class")
    if query_class not in QUERY_CLASSES:
        query_class = _classification_from_route_type(parsed.get("route_type"))
    if query_class not in QUERY_CLASSES:
        return _safe_classification("invalid_query_class")

    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0

    if query_class == "SYSTEM_INTERACTION":
        route_type = parsed.get("route_type")
        conversational_intent = "greeting" if route_type == "GREETING" else "general_chat"
        return {
            "query_class": query_class,
            "intent": "conversational",
            "conversational_intent": conversational_intent,
            "confidence": confidence,
            "reason": parsed.get("reason"),
        }

    if query_class == "OUT_OF_SCOPE":
        return {
            "query_class": query_class,
            "intent": "out_of_scope",
            "conversational_intent": "out_of_scope",
            "confidence": confidence,
            "reason": parsed.get("reason"),
        }

    return {
        "query_class": query_class,
        "intent": "manufacturing",
        "confidence": confidence,
        "reason": parsed.get("reason"),
    }


def _format_parameters(schema: dict) -> str:
    """
    Render one function's parameter list (names, required/optional flag,
    and description) straight from its JSON schema - this is the piece
    that used to be a separate hardcoded table in the prompt template
    ("machine-specific -> machine_id,start_date,end_date", etc). There is
    now exactly one place that knows a function's parameters:
    function_schemas.py. Adding, removing, renaming, or changing the
    "required" list of a parameter there changes what's shown here
    automatically - nothing in this file needs to change.
    """
    params = schema.get("parameters") or {}
    properties = params.get("properties") or {}
    required = set(params.get("required") or [])

    if not properties:
        return "no parameters"

    bits = []
    for pname, pschema in properties.items():
        flag = "required" if pname in required else "optional"
        pdesc = (pschema or {}).get("description")
        bits.append(f"{pname}[{flag}]" + (f": {pdesc}" if pdesc else ""))
    return "; ".join(bits)


def _format_function_schemas() -> str:
    """
    One block per function, built entirely from function_schemas.py - its
    name, its "short_description", and its full parameter list (names,
    required/optional, descriptions) via _format_parameters() above. No
    per-function table lives in this file at all: this is the single
    place that turns FUNCTION_SCHEMAS into the text the model sees, so
    adding, renaming, or re-describing a function or a parameter only
    ever requires editing function_schemas.py.

    PERFORMANCE: the "[intent_label]" bracket that used to follow every
    function name in the prompt was purely decorative from the model's
    point of view - route_query() always derives the real intent from
    the function NAME it returns (via _FUNCTION_INTENTS, built from this
    same schema), never from anything the model writes, so the label
    added prompt tokens without adding any selection signal. Dropped
    here; _FUNCTION_INTENTS below is unaffected since it reads
    schema["intent"] directly from function_schemas.py, not from this
    rendered text.

    Schemas that share an identical "intent" with an earlier entry (e.g.
    a legacy alias) are skipped in the PROMPT only - this is a generic
    dedupe rule, not a hardcoded function name, so it applies to any
    future alias too. The alias itself stays fully valid: if the model
    names it anyway, route_query() still accepts it (see _VALID_FUNCTIONS,
    built from ALL schemas, not just the deduped prompt list).
    """
    lines = []
    seen_intents = set()
    for schema in FUNCTION_SCHEMAS:
        if schema["intent"] in seen_intents:
            continue
        seen_intents.add(schema["intent"])
        desc = schema.get("short_description") or schema["description"]
        lines.append(
            f"{schema['name']}: {desc}\n"
            f"  params: {_format_parameters(schema)}"
        )
    return "\n".join(lines)


# PERFORMANCE NOTE: this template is intentionally short on the
# GREETING/GENERAL_CHAT/OUT_OF_SCOPE/GIBBERISH branches. In production,
# route_query() is only ever reached via llm/function_selector.py's
# select_function(), which llm/assistant.py's process_query() only calls
# AFTER classify_query() (the separate Classifier LLM call) has already
# returned MANUFACTURING_ANALYTICS - see _process_query_impl, which routes
# SYSTEM_INTERACTION/OUT_OF_SCOPE straight to generate_conversational_response
# and never calls select_function()/route_query() at all for those. So the
# elaborate OUT_OF_SCOPE examples (who-made-you/OpenAI/jokes/movies/etc,
# already covered exhaustively by the Classifier's own prompt) are dead
# weight on every real request; these four route types are kept here only
# as a cheap structural fallback (still parsed by route_query() below) in
# case the classifier itself is ever wrong, not as the primary defense.
# Trimming them is the single biggest lever on Router prompt-eval time
# without touching manufacturing routing logic (function selection,
# parameter extraction, date/machine handling, the "why" rule, or the
# NOT-MANUFACTURING-MACHINES guard), which are all still fully specified
# below exactly as before.
# PERFORMANCE NOTE (round 2, confirmed by real local timings): the
# Classifier already gates route_query() - it is only ever reached after
# classify_query() returns MANUFACTURING_ANALYTICS (see
# llm/assistant.py's _process_query_impl). So GREETING/GENERAL_CHAT/
# OUT_OF_SCOPE/GIBBERISH are kept ONLY as a one-line structural fallback
# (still fully parsed/returned by route_query() below) - their old
# per-type definitions and worked examples ("hi", "thank you",
# "uiwehjdn", "why was the server down", etc.) were pure duplication of
# the Classifier's own job and are gone. What's left is 100% manufacturing
# routing logic: metric vocabulary, the NOT-MANUFACTURING-MACHINES guard,
# the "why" rule, the full function/parameter list (schema-driven, single
# source of truth in function_schemas.py), OEE sub-metric disambiguation,
# and every argument-extraction rule - none of that changed. A few
# examples are still required verbatim by tests/test_prompt_optimization.py
# (e.g. "recommend a movie", "any recommendation for a named machine") and by
# test_router_prompt_distinguishes_assistant_identity_from_external_creator
# (the phrase "external subject"), so those are kept.
_ROUTER_PROMPT_TEMPLATE = """Routing engine. Output ONE JSON object only - no markdown/backticks/explanation.

STEP 1 - route_type, decide FIRST, before any function:
FUNCTION_CALL = ONE clear manufacturing request: a real metric + manufacturing context, or a machine comparison, (a comparison is a complete operation on its own without requiring an additional metric word). Never combine two or more distinct operations (two metrics, or a metric plus a comparison) into a single FUNCTION_CALL - see the CLARIFICATION rule below instead.
CLARIFICATION = manufacturing-related but genuinely can't be resolved into ONE concrete call - no operation/metric named at all, 2+ distinct operations requested in the same message (a request naming two or more metrics, e.g. "downtime and OEE", is ALWAYS CLARIFICATION with reason "multiple_analytics_requested" - never split into several calls, never execute more than one operation per request), 2+ machines named for an operation whose function only takes ONE machine (not a comparison, not a ranking) with no explicit request to compare them (reason "multiple_machines_single_operation" - see its own rule below), or truly ambiguous which single thing is meant
IMPORTANT DATE RULE: the Router does not resolve dates. For month-only ranges such as "April to May", "in April", or "April-May", select the correct function and return start_date/end_date as null; the downstream date resolver maps the stated month/range to the dataset's available year. If the current message gives NO date at all, leave start_date/end_date null. Downstream required-parameter validation will ask the user for dates when that function requires them (for example, compare_machine_analytics, which requires a date range). Do NOT invent a complete-dataset range for a comparison just because no dates were stated.
GREETING/GENERAL_CHAT/OUT_OF_SCOPE/GIBBERISH = use only if this is NOT actually a manufacturing function request (an external subject, a question about this assistant itself, a greeting, or nonsense) - rare here, already filtered upstream

Metrics (ONLY these count): oee, availability, performance, quality, downtime, rejection, production, comparison. Availability/Performance/Quality are OEE sub-metrics, each a complete metric on its own. Comparing machines side-by-side (e.g. "compare __MACHINE_3__ with __MACHINE_6__") is a complete FUNCTION_CALL on its own with no additional metric word required. Words like recommendation/analysis/summary/report are NOT metrics alone. FUNCTION_CALL needs a metric word + context (machine/plant/analytics topic), or a comparison operation.

CURRENT VS HISTORICAL: A request for "current status/state", "right now", "currently running/stopped", or "current active alarms" MUST use get_current_machine_status and requires no dates. For multiple named machines, pass every ID in machine_ids; for a plant-level current-state question omit the IDs so the server scopes it to the user's authorized machines. Set only_stopped=true only for a request asking which machines are currently stopped/experiencing current downtime. Set only_alarms=true for current active alarms. "Alarm history", "downtime history", "total downtime", and dated status requests are historical and must use their historical analytics function. Never route current status to get_machine_downtime.

NOT MANUFACTURING MACHINES - never resolve these as a machine, never put one in a machine_id/machine_ids argument: __NON_MACHINE_ENTITIES__. A query naming only one of these IT/office nouns (no real manufacturing machine alongside it) is OUT_OF_SCOPE. If genuinely unclear whether a noun is a machine, use CLARIFICATION instead of guessing.

A query beginning with "why"/"why was"/"why is"/"why did"/"reason for"/"cause of" about a manufacturing machine or plant equipment, with no explicit metric word (e.g. "why is __MACHINE_4__ not running"), is get_machine_downtime - unless a different metric is explicitly named, or its subject is one of the NOT MANUFACTURING MACHINES entities above (then OUT_OF_SCOPE).

MULTIPLE MACHINES FOR A SINGLE-MACHINE OPERATION: if the user names 2+ machines for a metric whose function takes only ONE machine (any single-machine metric function - OEE, downtime, rejection, production - never the comparison or ranking functions) and did NOT explicitly ask to compare them, this is CLARIFICATION with reason "multiple_machines_single_operation" - still return "function" (the single-machine function that metric maps to, from the list in STEP 2 below) and "arguments" with "machine_ids" listing every machine named, in order, plus any start_date/end_date the user actually stated (else null). Do not guess a single machine to run it for, and do not silently treat it as a comparison - only explicit compare wording (compare/vs/between) makes it a comparison FUNCTION_CALL instead.

CONTEXT RULE: use the PREVIOUS ANALYTICAL CONTEXT only when the CURRENT message contains a genuine backward reference such as "it", "its", "that machine", "which one", "which of them", "among them", "the other one", "same machine(s)", "again", "those machines", or "between them". The current message's explicit machine names always override prior context.
- Contextual ranking: after a previous comparison/ranking that defined a machine set, phrases such as "which one performed best?", "which of them has highest downtime?", "among them which has lowest rejection?", or "which machine is worst among those" mean rank ONLY the machines from that previous set. Use rank_machines_by_metric with those machine_ids.
- Contextual same-machine/same-dataset follow-ups: phrases such as "same machine", "same dataset", "what about its downtime?", or "what about the same machine?" reuse the previous analytical machine/date scope when the reference is clear.
- Independent ranking: "which machine has highest/lowest <metric>", "top N by <metric>", or "rank machines by <metric>" with NO backward reference is plant-wide/authorized-machine ranking. Use rank_machines_by_metric with machine_ids omitted/null.
- Never turn a contextual ranking into compare_machine_analytics unless the CURRENT message explicitly asks to compare machines side-by-side. Never invent a machine or machine set when no valid previous analytical context exists.

Examples:
"recommend a movie" -> {{"route_type":"OUT_OF_SCOPE"}}
"show downtime and OEE" (2 metrics in one message - never execute both, always ask the user to pick one) -> {{"route_type":"CLARIFICATION","reason":"multiple_analytics_requested"}}
"give me downtime and OEE of __MACHINE_1__" (still 2 distinct operations, even with a machine named - never execute both) -> {{"route_type":"CLARIFICATION","reason":"multiple_analytics_requested"}}
"give me OEE of __MACHINE_9__ and __MACHINE_7__" (one metric, but 2 machines for a single-machine function, no explicit compare wording - see STEP 2 below for the exact call shape) -> CLARIFICATION, reason "multiple_machines_single_operation"
"any recommendation for __MACHINE_9__" -> {{"route_type":"CLARIFICATION","reason":"ambiguous_request"}}
"compare __machine_3__ with __machine_6__ from april to may" -> {{"route_type":"FUNCTION_CALL","function":"compare_machine_analytics","arguments":{{"machine_ids":["__MACHINE_3__","__MACHINE_6__"],"start_date":"2026-04-01","end_date":"2026-05-31"}}}}
"why is __MACHINE_4__ not running" -> {{"route_type":"FUNCTION_CALL","function":"get_machine_downtime","arguments":{{"machine_id":"__MACHINE_4__","start_date":null,"end_date":null}}}}
"which machine has highest downtime" (independent ranking, no backward reference) -> {{"route_type":"FUNCTION_CALL","function":"rank_machines_by_metric","arguments":{{"metric":"downtime","order":"desc","limit":null,"start_date":null,"end_date":null,"machine_ids":null}}}}
"Compare __MACHINE_3__ and __MACHINE_7__" then "which one has higher downtime?" -> {{"route_type":"FUNCTION_CALL","function":"rank_machines_by_metric","arguments":{{"metric":"downtime","order":"desc","limit":null,"start_date":null,"end_date":null,"machine_ids":["__MACHINE_3__","__MACHINE_7__"]}}}}
"Compare __MACHINE_1__, __MACHINE_2__ and __MACHINE_3__" then "among them which has highest downtime?" -> {{"route_type":"FUNCTION_CALL","function":"rank_machines_by_metric","arguments":{{"metric":"downtime","order":"desc","limit":null,"start_date":null,"end_date":null,"machine_ids":["__MACHINE_1__","__MACHINE_2__","__MACHINE_3__"]}}}}
"Compare __MACHINE_1__, __MACHINE_2__ and __MACHINE_3__ from April to May" then "what about the same machine and same dataset?" -> reuse the previous machine/date scope in the new function arguments.
"Compare __MACHINE_1__, __MACHINE_2__ and __MACHINE_3__" (list EVERY machine named, in order, never drop any; dates remain null when unstated so downstream required-parameter validation asks for them) -> {{"route_type":"FUNCTION_CALL","function":"compare_machine_analytics","arguments":{{"machine_ids":["__MACHINE_1__","__MACHINE_2__","__MACHINE_3__"],"start_date":null,"end_date":null}},"missing_parameters":["start_date","end_date"]}}
"Compare all machines" / "compare every machine" / "compare all available machines" (never enumerate the machine list yourself) -> {{"route_type":"FUNCTION_CALL","function":"compare_machine_analytics","arguments":{{"machine_ids":null,"start_date":null,"end_date":null}}}}

STEP 2 - only if FUNCTION_CALL, pick exactly ONE (never invent a name, never call more than one, never bundle a second operation into the same call). Each function below lists its own real parameter names, whether each is required, and what it means - use exactly those names, only the ones listed for the function you pick, and only values the user actually stated (unstated = null).
{functions}

OEE sub-metric examples (availability/performance/quality alone are never CLARIFICATION - they are the OEE function's own metrics):
"performance of __MACHINE_7__" -> {{"route_type":"FUNCTION_CALL","function":"calculate_oee","arguments":{{"machine_id":"__MACHINE_7__","start_date":null,"end_date":null}}}}
"what is the overall OEE of __MACHINE_7__" ("overall" = whole period, the named machine stays) -> {{"route_type":"FUNCTION_CALL","function":"calculate_oee","arguments":{{"machine_id":"__MACHINE_7__","start_date":null,"end_date":null}}}}
"show availability, performance and quality for __MACHINE_7__ in January 2025" (all OEE components of ONE machine: one call, never a clarification) -> {{"route_type":"FUNCTION_CALL","function":"calculate_oee","arguments":{{"machine_id":"__MACHINE_7__","start_date":"2025-01-01","end_date":"2025-01-31"}}}}
"overall OEE of __MACHINE_7__ for the complete dataset" (complete dataset = whole recorded history; leave dates null, the backend resolves them) -> {{"route_type":"FUNCTION_CALL","function":"calculate_oee","arguments":{{"machine_id":"__MACHINE_7__","start_date":null,"end_date":null}}}}
"plant-wide performance" -> {{"route_type":"FUNCTION_CALL","function":"get_oee_analytics","arguments":{{"start_date":null,"end_date":null}}}}
"give me OEE of __MACHINE_9__ and __MACHINE_7__" (see the MULTIPLE MACHINES FOR A SINGLE-MACHINE OPERATION rule above - still return the single-machine function and every machine named, just as CLARIFICATION) -> {{"route_type":"CLARIFICATION","function":"calculate_oee","arguments":{{"machine_ids":["__MACHINE_9__","__MACHINE_7__"],"start_date":null,"end_date":null}},"reason":"multiple_machines_single_operation"}}

Rules:
- Arguments = only what the user literally said, raw wording ("machine 1", "last month"), never normalized/invented. Unstated = null.
- Availability/Performance/Quality/OEE named with a machine -> calculate_oee, that machine_id (never get_oee_analytics, never CLARIFICATION). Named plant-wide, or no machine named -> get_oee_analytics (the application then asks the user to choose machine-wise or plant-wide when no plant word was used). A metric question that names no machine is never "incomplete". A named machine always outranks plant-wide wording elsewhere in the same query, for any metric.
- Compare wording (compare/vs/better-worse/between X and Y machines) -> scope=Comparison, use the comparison function's machine_ids array (see its own parameter list above) - not multi-metric. List EVERY machine the user named in machine_ids, in the order they said them, however many there are (2, 3, 5, ...) - never drop any of them and never split into several two-machine calls. "Compare all machines"/"every machine"/"all available machines" -> machine_ids:null (never enumerate the full list yourself).
- Ranking wording (highest/lowest/most/least/best/worst/top N/rank) about "which machine(s)" with NO specific machine named in the CURRENT message -> rank_machines_by_metric (metric + order, limit only for "top N"), never compare_machine_analytics, never a machine_ids value from History (see CONTEXT RULE).
- Plant words (plant/factory/overall/all machines) = data scope not machine - never drop a named machine.
- Machine-scope words, no machine named (machine-wise/per machine) -> machine-specific function, machine_id null.
- Infer scope whenever possible; leave ambiguous only if truly unclear.
- missing_parameters = required params with no value found. confidence = 0.0-1.0.

History: {history}
User: {query}

JSON shape:
{{"route_type":"","function":null,"arguments":{{}},"missing_parameters":[],"confidence":0.0,"reason":null}}"""

# The NOT MANUFACTURING MACHINES list is substituted here (via a plain
# .replace(), not a .format() placeholder) so _ROUTER_PROMPT_TEMPLATE's
# public shape - a template with exactly {functions}/{history}/{query}
# left to fill in via .format() - is unchanged for existing callers
# (e.g. tests/test_prompt_optimization.py calls
# _ROUTER_PROMPT_TEMPLATE.format(functions=..., history=..., query=...)
# directly). Built from constants.NON_MACHINE_ENTITIES, the same single
# source of truth used by llm/function_selector.py's fallback-extraction
# guard.
# PERFORMANCE: a display-only, deduped version of NON_MACHINE_ENTITIES for
# the Router prompt - drops a plural whenever its singular form is also in
# the set (e.g. "servers" is dropped because "server" is already listed),
# since this is a semantic instruction to the model, not an exact-string
# match, so listing both forms of the same noun teaches it nothing extra.
# The underlying constants.NON_MACHINE_ENTITIES set itself is NOT changed
# and is still used verbatim (all 29 words, singular and plural) by
# llm/function_selector.py's deterministic fallback-extraction guard -
# only what gets printed into the LLM prompt is condensed.
def _condensed_non_machine_entities() -> str:
    singular_shown = {
        word for word in NON_MACHINE_ENTITIES
        if not (word.endswith("s") and word[:-1] in NON_MACHINE_ENTITIES)
    }
    return ", ".join(sorted(singular_shown))


_ROUTER_PROMPT_TEMPLATE = _ROUTER_PROMPT_TEMPLATE.replace(
    "__NON_MACHINE_ENTITIES__", _condensed_non_machine_entities()
)

# The function-schema block is identical on every request (it only ever
# changes if function_schemas.py itself is edited, which happens at
# deploy time, not per-request) - build it once at import time instead
# of re-walking FUNCTION_SCHEMAS and rebuilding the same string on every
# single route_query() call.
_FUNCTIONS_BLOCK = _format_function_schemas()

# The portion of the prompt before the per-request History/User values is
# also entirely static - pre-render it once so each request only pays for
# a cheap trailing .format(), not re-substituting the (much larger)
# functions block every time.
_ROUTER_PROMPT_PREFIX = _ROUTER_PROMPT_TEMPLATE.split("History: {history}")[0].format(functions=_FUNCTIONS_BLOCK)
_ROUTER_PROMPT_SUFFIX = "History: {history}" + _ROUTER_PROMPT_TEMPLATE.split("History: {history}", 1)[1]


def _format_history(chat_history) -> str:
    if not chat_history:
        return "(none)"
    lines = []
    for turn in chat_history[-6:]:
        role = turn.get("role", "user")
        content = turn.get("content", "")
        lines.append(f"[{role}] {content}")
    return "\n".join(lines)


def _safe_confidence(parsed: dict) -> float:
    try:
        return float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _format_router_context(chat_history) -> str:
    """
    Build a compact Router context from the most recent turns.

    Prefer the structured ``result`` saved on successful assistant messages:
    it already contains the previous function and resolved arguments, so the
    Router does not need to reconstruct machine/date scope from a long prose
    answer. Fall back to a very small textual history only when structured
    state is unavailable (for example, older tests or imported conversations).
    """
    if not chat_history:
        return "(none)"

    # Find the latest successful analytical turn with structured state.
    for turn in reversed(chat_history):
        if turn.get("role") != "assistant":
            continue
        result = turn.get("result")
        if not isinstance(result, dict) or not result.get("function_name"):
            continue
        function_name = result.get("function_name")
        args = result.get("arguments") or {}
        context = [f"Previous function: {function_name}"]
        for key in ("machine_id", "machine_ids", "metric", "order", "start_date", "end_date"):
            value = args.get(key)
            if value is None:
                continue
            context.append(f"{key}: {value}")
        user_query = None
        try:
            idx = chat_history.index(turn)
            if idx > 0 and chat_history[idx - 1].get("role") == "user":
                user_query = chat_history[idx - 1].get("content")
        except (ValueError, TypeError):
            user_query = None
        if user_query:
            context.insert(0, f"Previous user request: {user_query}")
        return "\n".join(context)

    # No structured state available: keep only the last two short turns.
    lines = []
    for turn in chat_history[-2:]:
        role = turn.get("role", "user")
        content = str(turn.get("content", "")).strip()
        if content:
            # Avoid feeding a huge previous generated answer back to the Router.
            content = content[:800]
            lines.append(f"[{role}] {content}")
    return "\n".join(lines) if lines else "(none)"


# The Router prompt is materially larger than the Classifier prompt. Keep a
# 4K context for Router calls so a ~3.5-3.9K token prompt plus its compact JSON
# completion is not silently truncated by Ollama/fallback providers.
# 600 completion tokens: Groq's GPT-OSS models count their (hidden) reasoning against this allowance. At 200, a
# follow-up that needs more thought ("among both which has more rejections") used it up before writing any JSON,
# and Groq rejected the empty reply (json_validate_failed). The JSON itself stays short; generation stops there.
_ROUTER_OPTIONS = {**DEFAULT_OPTIONS, "num_ctx": 4096, "num_predict": 600}


def _safe_default(reason: str) -> dict:
    """
    Returned whenever the router's own output can't be trusted (LLM
    unavailable, malformed JSON, or a function name that doesn't exist in
    function_schemas.py). Always routes to CLARIFICATION rather than
    guessing a function or inventing arguments, so a broken/odd LLM reply
    can never silently execute the wrong analysis.
    """
    return {
        "route_type": "CLARIFICATION",
        "intent": "clarification",
        "function": None,
        "arguments": {},
        "missing_parameters": [],
        "confidence": 0.0,
        "reason": reason,
    }


_EXAMPLE_SLOT = re.compile(r"__(MACHINE|machine)_(\d)__")
_example_machines_cache: list = []


def _example_machine_names() -> list:
    """Names for the prompt's example questions, taken from the configured machine registry (so no machine name or
    ID is written in code); neutral names when the registry cannot be read."""
    if _example_machines_cache:
        return _example_machines_cache
    try:
        from llm.machine_resolver import get_resolver
        names = [m["machine_name"] for m in get_resolver().all_machines() if m.get("machine_name")]
    except Exception:
        names = []
    names = list(dict.fromkeys(names))[:9]
    if len(names) < 9:
        names += [f"Machine-{n}" for n in range(len(names) + 1, 10)]
    _example_machines_cache[:] = names
    return names


def _with_example_machines(prompt: str) -> str:
    names = _example_machine_names()

    def fill(match):
        name = names[int(match.group(2)) - 1]
        return name.lower() if match.group(1) == "machine" else name
    return _EXAMPLE_SLOT.sub(fill, prompt)


def route_query(user_query: str, chat_history=None) -> dict:
    """
    The single LLM call that decides intent + function + raw argument
    values for one user query. Pure routing - never calls a backend
    function, never normalizes a machine name or date, never validates
    anything. That is left entirely to the existing machine_resolver,
    date_resolver, and validators that run after this returns.
    """
    prompt = _with_example_machines(_ROUTER_PROMPT_PREFIX) + _ROUTER_PROMPT_SUFFIX.format(
        history=_format_router_context(chat_history),
        query=user_query,
    )

    try:
        response = ask_llm(prompt, label="Router", options=_ROUTER_OPTIONS)
    except Exception:
        return _safe_default("router_unavailable")

    cleaned = response.replace("```json", "").replace("```", "").strip()
    # Safe Router diagnostic: record exactly what the Router parser received
    # (never credentials). This distinguishes provider failure, malformed
    # JSON, and an LLM semantic routing decision during live E2E tests.
    logger.info("[ROUTER RAW OUTPUT] %s", cleaned[:4000])
    print(f"[ROUTER RAW OUTPUT] {cleaned[:4000]}")
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return _safe_default("unparseable_response")

    try:
        parsed = json.loads(match.group())
    except (ValueError, TypeError):
        return _safe_default("unparseable_response")

    if not isinstance(parsed, dict):
        return _safe_default("malformed_response")

    route_type = parsed.get("route_type")
    if route_type not in ROUTE_TYPES:
        return _safe_default("invalid_route_type")

    function_name = parsed.get("function")
    if route_type == "FUNCTION_CALL":
        if function_name not in _VALID_FUNCTIONS:
            # Never execute/invent a function that isn't in
            # function_schemas.py - ask for clarification instead of
            # guessing.
            return _safe_default("unknown_function")
        # The intent label is derived from the schema, never taken from
        # the model's own "intent" field - this makes an invented label
        # structurally impossible, not just something the prompt asks it
        # not to do.
        intent = _FUNCTION_INTENTS[function_name]
    elif route_type == "CLARIFICATION" and parsed.get("reason") in _CLARIFICATION_REASONS_WITH_PAYLOAD and function_name in _VALID_FUNCTIONS:
        # "multiple_machines_single_operation" is the one CLARIFICATION
        # reason where the router's own function/arguments are still
        # useful downstream (see section 6 of the master fix) - keep
        # them instead of discarding, but still route as CLARIFICATION
        # (never execute anything here).
        intent = _ROUTE_TYPE_INTENT[route_type]
    else:
        function_name = None
        intent = _ROUTE_TYPE_INTENT[route_type]

    arguments = parsed.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}

    missing_parameters = parsed.get("missing_parameters")
    if not isinstance(missing_parameters, list):
        missing_parameters = []

    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0

    return {
        "route_type": route_type,
        "intent": intent,
        "function": function_name,
        "arguments": arguments,
        "missing_parameters": missing_parameters,
        "confidence": confidence,
        "reason": parsed.get("reason"),
    }
