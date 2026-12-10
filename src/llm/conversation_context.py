"""Conservative multi-turn context: reuse the previous analysis only for clear follow-ups.

Chat history comes from the current UI session (``{"role", "content", "result"}`` entries, where
``result`` carries the executed ``function_name`` and resolved ``arguments``). Nothing is persisted.

Rules (each is a clear follow-up; anything else is treated as an independent question):

* **Period-only follow-up** - the message names a period ("Show production for September 2025",
  "Show complete available history", "What about last month?") but no machine, no other machine
  metric and no plant scope: the previous analysis is repeated for the new period.
* **Same-metric follow-up without a machine** - the message asks for the same metric family as the
  previous analysis, names no machine and no plant scope, and that function requires one machine:
  the previous single machine is reused. A message that names a machine never inherits one.
* **Period comparison** - "compare both periods / the two months / these periods": the two most recent
  results of the same function and machine scope with different periods are compared from their
  stored backend values (no recalculation, no LLM arithmetic).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

MONTH_WORDS = {
    "january", "jan", "february", "feb", "march", "mar", "april", "apr", "may", "june", "jun", "july",
    "jul", "august", "aug", "september", "sep", "sept", "october", "oct", "november", "nov", "december",
    "dec", "today", "yesterday", "week", "month", "year", "quarter", "monday", "tuesday", "wednesday",
    "thursday", "friday", "saturday", "sunday",
}

_PLANT_SCOPE_RE = re.compile(r"\b(plant|factory|all\s+machines|every\s+machine|each\s+machine|fleet|"
                             r"machine[- ]wise|across\s+(?:all\s+)?machines|which\s+machines?)\b", re.I)
_METRIC_FAMILY_RE = {
    "production": re.compile(r"\b(production|produced?|output|parts?|units?)\b", re.I),
    "oee": re.compile(r"\b(oee|availability|performance|quality)\b", re.I),
    "downtime": re.compile(r"\b(downtime|down\s*time|idle|stoppages?)\b", re.I),
    "rejection": re.compile(r"\b(reject\w*|scrap\w*)\b", re.I),
    "setup": re.compile(r"\b(setups?|changeovers?)\b", re.I),
    "alarm": re.compile(r"\b(alarms?|notifications?)\b", re.I),
}
_FUNCTION_FAMILY = {
    "get_machine_production_summary": "production", "get_production_summary": "production",
    "get_plant_production_summary": "production", "calculate_oee": "oee", "get_oee_analytics": "oee",
    "get_machine_downtime": "downtime", "get_downtime_analytics": "downtime",
    "get_machine_rejection": "rejection", "get_rejection_analytics": "rejection",
    "get_machine_setup_time": "setup", "get_machine_alarm_history": "alarm",
    "investigate_machine_performance": "oee",
}
# Follow-up selections whose period (and scope) was taken from the previous answer: the date step keeps that period
# instead of dropping it as a stale payload, and a plant-wide previous answer keeps its scope (llm/assistant.py,
# llm/request_scope.py). "which alarm came most", "how many setups was that" (pronoun_followup) and the 23 Nov 2026
# follow-ups lost their period and asked for one.
PERIOD_CARRYING_CONTEXTS = frozenset({
    "relative_period_followup", "metric_switch_followup", "shift_split_followup", "pronoun_followup",
    "machine_switch_followup", "machine_comparison_followup", "ranking_followup", "why_followup", "daily_followup"})
_PERIOD_COMPARE_RE = re.compile(
    r"\bcompare\s+(?:both|the\s+two|these|those|the)\s+(?:periods?|months?|ranges?|years?|weeks?)\b|"
    r"\bcompare\s+(?:them|both)\b|\b(?:difference|change)\s+between\s+(?:the\s+)?(?:two|both)\s+"
    r"(?:periods?|months?)\b", re.I)


def is_date_word(value) -> bool:
    """A router-extracted 'machine' that is really a month/period word (e.g. 'September')."""
    words = re.findall(r"[a-z]+", str(value or "").casefold())
    return bool(words) and all(w in MONTH_WORDS or w in {"of", "the", "last", "this", "next"} for w in words)


def _families(text: str) -> set:
    return {name for name, rx in _METRIC_FAMILY_RE.items() if rx.search(text or "")}


def previous_results(chat_history, limit: int = 4) -> List[Dict[str, Any]]:
    out = []
    for turn in reversed(chat_history or []):
        if turn.get("role") != "assistant":
            continue
        result = turn.get("result")
        if isinstance(result, dict) and result.get("function_name") == "multi_analytics_call":
            # several measures answered together: a follow-up ("and last month?") repeats all of them - seen as the
            # first measure's analysis carrying the others (llm/assistant.py runs the list)
            calls = [c for c in ((result.get("raw_data") or {}).get("calls") or []) if c.get("function")]
            if not calls:
                continue
            args = {k: v for k, v in (result.get("arguments") or {}).items() if k not in ("measures", "machine_names")}
            first_machine = (calls[0].get("arguments") or {}).get("machine_id") or args.get("machine_id")
            scope_keys = ("machine_ids", "start_date", "end_date", "_also_functions", "measures", "machine_names")

            def own(call):    # what sets this part apart besides the period: its metric, and its machine if different
                return {k: v for k, v in (call.get("arguments") or {}).items()
                        if k not in scope_keys and not (k == "machine_id" and v == first_machine)}

            args.update(own(calls[0]))
            if len(calls) > 1:
                args["_also_functions"] = [{"function": c["function"], "arguments": own(c)} if own(c) else c["function"]
                                           for c in calls[1:]]
            result = dict(result, function_name=calls[0]["function"], arguments=args)
        if isinstance(result, dict) and result.get("function_name"):
            out.append(result)
            if len(out) >= limit:
                break
    return out


def _single_machine(arguments: Dict[str, Any]) -> Optional[str]:
    if arguments.get("machine_id"):
        return arguments["machine_id"]
    ids = arguments.get("machine_ids") or []
    return ids[0] if len(ids) == 1 else None


# a back-reference to several machines ("among them", "which of these", "both", "their") rather than to one ("it")
_PLURAL_REFERENCE = re.compile(r"\b(?:them|those|these|their|both|the\s+(?:two|three|four)|all\s+of\s+them)\b", re.I)
# functions that work on a set of machines: "among them" with only one machine behind it is asked, not guessed
_SET_FUNCTIONS = {"rank_machines_by_metric", "compare_machine_analytics"}


def is_plural_reference(user_query: str) -> bool:
    return bool(_PLURAL_REFERENCE.search(user_query or ""))


def referenced_machines(chat_history, plural: bool = True) -> Optional[List[str]]:
    """The machines a back-reference points to, oldest first.

    The previous answer covered several machines: exactly those. It covered one machine: a singular reference ("its
    downtime") means that machine; a plural one ("among them") means every machine discussed one at a time in the
    answers before it, back to the first answer that covered several machines or the plant (CY-52's OEE, then
    NOVA-02's downtime, then "among them which had the highest OEE" -> CY-52 and NOVA-02). None when the previous
    answer names no machine (a plant answer keeps its own scope)."""
    collected: List[str] = []
    for i, result in enumerate(previous_results(chat_history, 8)):
        args = result.get("arguments") or {}
        one = _single_machine(args)
        if not one:
            if i == 0:
                return [m for m in args.get("machine_ids") or [] if m] or None
            break
        if one not in collected:
            collected.append(one)
        if not plural:
            break
    return list(reversed(collected)) or None


# Words a period follow-up may consist of besides the period itself ("What about the day before?", "and for last
# week?", "show the same for September 2025"). Anything else ("weather", "Bengaluru") makes it a different question.
_FOLLOWUP_FILLER = {
    "what", "about", "how", "and", "also", "then", "now", "the", "a", "an", "for", "of", "in", "on", "at", "is", "was",
    "were", "are", "be", "show", "me", "give", "tell", "same", "it", "that", "this", "those", "these", "please",
    "again", "instead", "just", "only", "from", "to", "till", "until", "through", "between", "before", "after",
    "previous", "next", "last", "past", "first", "earlier", "later", "prior", "following", "period", "range", "dates",
    "day",
    "date", "days", "weeks", "months", "years", "result", "results", "value", "values", "data", "figure", "figures",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "whole", "entire", "full",
    "complete", "dataset", "history", "available", "so", "far", "up", "can", "you", "do", "same", "there",
}


def _only_period_words(query: str) -> bool:
    """True when every word is a period, filler or metric word - the message adds nothing but a new period."""
    metric_words = re.compile("|".join(rx.pattern for rx in _METRIC_FAMILY_RE.values()), re.I)
    for word in re.findall(r"[a-z]+", (query or "").casefold()):
        if word in MONTH_WORDS or word in _FOLLOWUP_FILLER or metric_words.fullmatch(word):
            continue
        if re.fullmatch(r"(st|nd|rd|th)", word):
            continue
        return False
    return True


def period_only_followup(user_query: str, chat_history, has_date_expression: bool,
                         mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """Selection that repeats the previous analysis for a new period, or None."""
    if not has_date_expression or mentions_machine or _PLANT_SCOPE_RE.search(user_query or ""):
        return None
    if not _only_period_words(user_query):
        return None                      # "What is the weather in Bengaluru today?" is not a period follow-up
    prev = previous_results(chat_history, 1)
    if not prev:
        return None
    prev = prev[0]
    family = _FUNCTION_FAMILY.get(prev["function_name"])
    asked = _families(user_query)
    if asked and asked != {family}:
        return None                                    # a different metric is a new question
    keep = {k: v for k, v in (prev.get("arguments") or {}).items()
            if k not in ("start_date", "end_date") and v not in (None, "", [])}
    return {"intent": "manufacturing", "function": prev["function_name"], "arguments": keep,
            "context": "period_followup"}


def inherited_machine(function_name: str, user_query: str, chat_history,
                      mentions_machine: bool) -> Optional[str]:
    """Machine of the previous same-metric single-machine analysis, for a follow-up naming none."""
    if mentions_machine or _PLANT_SCOPE_RE.search(user_query or ""):
        return None
    prev = previous_results(chat_history, 1)
    if not prev:
        return None
    prev = prev[0]
    if _FUNCTION_FAMILY.get(prev["function_name"]) != _FUNCTION_FAMILY.get(function_name):
        return None
    return _single_machine(prev.get("arguments") or {})


_PRONOUN_RE = re.compile(r"\b(it|its|that|this|them|those|these|the\s+same|"
                         r"which\s+(?:component|reason|shift|one|alarm|alarm\s+code|code))\b"
                         r"|^\s*(?:break\s+it\s+down|show\s+(?:it|only)|now\s+compare|and\s+)", re.I)
_FAMILY_FUNCTION = {
    "production": ("get_machine_production_summary", {"calculation_method": "production_screen"}),
    "oee": ("calculate_oee", {}), "downtime": ("get_machine_downtime", {}),
    "rejection": ("get_machine_rejection", {}), "setup": ("get_machine_setup_time", {}),
    "alarm": ("get_machine_alarm_history", {}),
}
_COMPARE_FAMILY_FUNCTION = {"production": "get_production_summary"}


def _plant_functions():
    """Plant-wide function per metric family, from the shared scope table (constants.SCOPE_ANALYSIS_TYPES)."""
    from constants import SCOPE_ANALYSIS_TYPES
    return {family: entry["plant_function"] for family, entry in SCOPE_ANALYSIS_TYPES.items()}


_PLANT_FAMILY_FUNCTION = _plant_functions()
_PLANT_FUNCTIONS = set(_PLANT_FAMILY_FUNCTION.values()) | {"get_plant_production_summary"}


def pronoun_followup(user_query: str, chat_history, mentioned_ids) -> Optional[Dict[str, Any]]:
    """Follow-ups that refer back to the previous analysis: "Show it by day", "Break it down by reason",
    "Which component is lowest?", "Show its OEE", "Now compare it with VC-38", "Compare that reason with HMC-2".

    The previous single machine (and its period) is reused; a newly named machine is ADDED for a comparison.
    Only applies when the message refers back (pronoun / elliptical wording) and the previous turn was a
    single-machine analysis.
    """
    q = user_query or ""
    # "the same", "them", "both" after an answer about a set of machines means every machine in that set
    plural = is_plural_reference(q) or bool(re.search(r"\bthe\s+same\b", q, re.I))
    if not (_PRONOUN_RE.search(q) or plural) or _PLANT_SCOPE_RE.search(q):
        return None
    if (is_plural_reference(q) or _WHICH_ONE_RE.search(q)) and _RANK_WORD_RE.search(q)             and len(referenced_machines(chat_history) or []) >= 2:
        # "among them which has the highest downtime", "which one is the highest?" after several machines: a ranking
        # of those machines (ranking_followup), not the last machine's own value
        return None
    prev = previous_results(chat_history, 1)
    if not prev:
        return None
    prev = prev[0]
    args = prev.get("arguments") or {}
    # after a ranking, "its" / "that machine" is the machine ranked first ("which one is the highest?" -> "show its
    # rejection"); the ranking's own measure is not carried over (it named several machines' values)
    ranked_first = _ranked_first(prev) if prev["function_name"] == "rank_machines_by_metric" else None
    group = _discussed_set(prev) if plural else []
    machine = _single_machine(args) or ranked_first
    if not machine and len(group) < 2:
        return None
    family = None if (ranked_first or len(group) >= 2) else _FUNCTION_FAMILY.get(prev["function_name"])
    asked = _families(q)
    if re.search(r"\b(components?|availability|performance|quality)\b", q, re.I):
        asked = {"oee"}
    if re.search(r"\breasons?\b", q, re.I) and not asked:
        asked = {family if family in ("downtime", "rejection") else "downtime"}
    target = next(iter(asked)) if len(asked) == 1 else family
    if target is None:
        return None
    dates = {k: args[k] for k in ("start_date", "end_date") if args.get(k)}
    others = [m for m in (mentioned_ids or []) if m != machine]
    if len(group) >= 2 and not [m for m in (mentioned_ids or []) if m not in group]:
        # "what are the downtime reasons for the same" after "among them which had the lowest downtime" (NOVA and
        # NOVA-02): the reasons of each of those machines, one combined answer - not only the machine ranked first
        function, extra = _FAMILY_FUNCTION.get(target, (None, {}))
        if not function:
            return None
        out = {"machine_id": group[0], **dates, **extra}
        out["_also_functions"] = [{"function": function, "arguments": {"machine_id": m, **extra}} for m in group[1:]]
        return {"intent": "manufacturing", "function": function, "arguments": out, "context": "pronoun_followup"}
    if not machine:
        return None
    if re.search(r"\b(compare|comparison|versus|vs\.?|against|with)\b", q, re.I) and others:
        function = _COMPARE_FAMILY_FUNCTION.get(target, "compare_machine_analytics")
        extra = {"calculation_method": "production_screen"} if target == "production" else {}
        return {"intent": "manufacturing", "function": function,
                "arguments": {"machine_ids": [machine, *others], **dates, **extra}, "context": "pronoun_followup"}
    if others:
        return None                                   # a different machine named without comparing: new question
    function, extra = _FAMILY_FUNCTION.get(target, (prev["function_name"], {}))
    return {"intent": "manufacturing", "function": function,
            "arguments": {"machine_id": machine, **dates, **extra}, "context": "pronoun_followup"}


def _declared_params(function_name: str) -> set:
    """Parameters a function accepts, from its schema (llm/function_schemas.py) - never a local list."""
    from llm.function_schemas import FUNCTION_SCHEMAS
    schema = next((s for s in FUNCTION_SCHEMAS if s.get("name") == function_name), None)
    return set(((schema or {}).get("parameters") or {}).get("properties") or {})


def contextual_scope(selection: Optional[Dict[str, Any]], user_query: str, chat_history,
                     has_date_expression: bool, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """A follow-up that refers back to the previous answer ("among them which has the lowest utilization",
    "which of these had the most downtime") keeps that answer's machines and period, whichever rule or shortcut
    chose the analysis. Applies to any selected function: the previous machine scope is carried into the parameter
    the function's schema declares (machine_ids for several machines, machine_id for one). A question that names a
    machine, has no backward reference, or already has its own scope is left exactly as selected."""
    if not selection or not selection.get("function") or mentions_machine:
        return selection
    from llm.function_selector import _has_contextual_reference      # the project's shared back-reference wording
    if not _has_contextual_reference(user_query):
        return selection
    args = dict(selection.get("arguments") or {})
    if args.get("machine_id") or args.get("machine_ids"):
        return selection
    prev = _previous(chat_history)
    if not prev:
        return selection
    prev_args = prev.get("arguments") or {}
    plural = is_plural_reference(user_query)
    machines = referenced_machines(chat_history, plural=plural)
    if not machines:
        return selection
    declared = _declared_params(selection["function"])
    if "machine_ids" in declared:
        if plural and len(machines) < 2 and selection["function"] in _SET_FUNCTIONS:
            # "among them" with one machine behind it: which machines are meant is asked, never the whole plant
            return {"intent": "manufacturing", "deterministic": "which_machines", "arguments": {}}
        args["machine_ids"] = machines
    elif "machine_id" in declared and len(machines) == 1:
        args["machine_id"] = machines[0]
    else:
        return selection                  # e.g. several machines for a one-machine function: usual choice flow
    if not has_date_expression and not (args.get("start_date") or args.get("end_date")):
        args.update({k: prev_args[k] for k in ("start_date", "end_date") if prev_args.get(k)})
    return dict(selection, arguments=args, context=selection.get("context") or "contextual_scope")


# ---- follow-ups that change one thing about the previous analysis (reviewer finding: context was not kept) ----
_RELATIVE_PERIOD_RE = re.compile(
    r"\b(?:the\s+)?(day|week|month|period)\s+(before|after)\b|"
    r"\b(previous|prior|next|following)\s+(day|period)\b", re.I)
_SHIFT_SPLIT_RE = re.compile(r"\b(shift[- ]?wise|by\s+shifts?|per\s+shift|each\s+shift|for\s+each\s+shift|"
                             r"split\s+(?:it\s+)?by\s+shift|across\s+shifts)\b", re.I)
_SHIFT_FAMILIES = {"oee", "downtime", "rejection", "production"}


def _previous(chat_history) -> Optional[Dict[str, Any]]:
    prev = previous_results(chat_history, 1)
    return prev[0] if prev else None


def _scope_of(prev: Dict[str, Any]) -> Dict[str, Any]:
    """The previous analysis's machine scope: {"machine_id": ...} for one machine, {} for the plant, None otherwise."""
    args = prev.get("arguments") or {}
    machine = _single_machine(args)
    if machine:
        return {"machine_id": machine}
    if prev.get("function_name") in _PLANT_FUNCTIONS:
        return {}
    return None


def _shifted_period(start: str, end: str, unit: str, direction: int):
    """The period before/after [start, end]: one day next to it, the same span moved by a week, the adjacent
    calendar month, or (for "period") the adjacent span of the same length."""
    from datetime import date, timedelta
    s, e = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    if unit == "day":
        d = s - timedelta(days=1) if direction < 0 else e + timedelta(days=1)
        return d, d
    if unit == "week":
        return s + timedelta(days=7 * direction), e + timedelta(days=7 * direction)
    if unit == "month":
        if direction < 0:
            last = s.replace(day=1) - timedelta(days=1)
            return last.replace(day=1), last
        first = (e.replace(day=28) + timedelta(days=4)).replace(day=1)
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        return first, nxt - timedelta(days=1)
    span = (e - s).days + 1
    return s + timedelta(days=span * direction), e + timedelta(days=span * direction)


def relative_period_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"What about the day before?" / "and the week after?": the previous analysis for the adjacent period."""
    q = user_query or ""
    m = _RELATIVE_PERIOD_RE.search(q)
    if not m or mentions_machine or not _only_period_words(q):
        return None
    prev = _previous(chat_history)
    args = (prev or {}).get("arguments") or {}
    if not prev or not args.get("start_date") or not args.get("end_date"):
        return None
    unit = (m.group(1) or m.group(4) or "period").lower()
    word = (m.group(2) or m.group(3) or "").lower()
    direction = -1 if word in ("before", "previous", "prior") else 1
    start, end = _shifted_period(args["start_date"], args["end_date"], unit, direction)
    keep = {k: v for k, v in args.items() if k not in ("start_date", "end_date") and v not in (None, "", [])}
    return {"intent": "manufacturing", "function": prev["function_name"],
            "arguments": {**keep, "start_date": start.isoformat(), "end_date": end.isoformat()},
            "context": "relative_period_followup"}


def shift_split_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Show the same result shift-wise": the previous metric, machine (or plant) and period, split by shift."""
    q = user_query or ""
    if not _SHIFT_SPLIT_RE.search(q) or mentions_machine:
        return None
    prev = _previous(chat_history)
    if not prev:
        return None
    asked = _families(q)
    if prev["function_name"] == "rank_machines_by_metric":
        return _ranking_by_shift(prev, asked)
    family = _FUNCTION_FAMILY.get(prev["function_name"])
    metric = next(iter(asked)) if len(asked) == 1 else family
    if metric not in _SHIFT_FAMILIES:
        return None
    scope = _scope_of(prev)
    if scope is None:
        return None
    args = prev.get("arguments") or {}
    requested = args.get("requested_metric")
    shift_metric = requested if metric == "oee" and requested in ("availability", "performance", "quality") else metric
    dates = {k: args[k] for k in ("start_date", "end_date") if args.get(k)}
    out = {**scope, **dates, "metric": shift_metric}
    if not scope:
        out["scope"] = "plant"
    if not asked:
        # the previous answer covered several measures ("production and downtime"): every one of them by shift
        others = [_FUNCTION_FAMILY.get(f.get("function") if isinstance(f, dict) else f)
                  for f in args.get("_also_functions") or []]
        others = [m for m in dict.fromkeys(others) if m in _SHIFT_FAMILIES and m != shift_metric]
        if others:
            out["_also_functions"] = [{"function": "get_shift_analytics", "arguments": {"metric": m}} for m in others]
    return {"intent": "manufacturing", "function": "get_shift_analytics", "arguments": out,
            "context": "shift_split_followup"}


def _ranking_by_shift(prev: Dict[str, Any], asked: set) -> Dict[str, Any]:
    """"Show the same results shift-wise" after a ranking: the ranked measure and period by configured shift - for
    the whole plant when the ranking covered every machine, otherwise for each ranked machine (one combined answer).
    A measure without a shift-wise calculation gets a plain statement instead of a guessed analysis."""
    from analytics.shift_analytics import SUPPORTED_METRICS        # the measures that exist by shift
    args = prev.get("arguments") or {}
    metric = next(iter(asked)) if len(asked) == 1 else args.get("metric")
    if metric not in SUPPORTED_METRICS:
        return {"intent": "manufacturing", "deterministic": "shift_unsupported", "arguments": {"metric": metric}}
    dates = {k: args[k] for k in ("start_date", "end_date") if args.get(k)}
    data = (prev.get("raw_data") or {}).get("data") or {}
    subset = list(data.get("scope_machine_ids") or []) if data.get("scope") == "subset" else []
    if not subset:
        return {"intent": "manufacturing", "function": "get_shift_analytics",
                "arguments": {**dates, "metric": metric, "scope": "plant"}, "context": "shift_split_followup"}
    out = {"machine_id": subset[0], **dates, "metric": metric}
    if len(subset) > 1:
        out["_also_functions"] = [{"function": "get_shift_analytics", "arguments": {"machine_id": m, "metric": metric}}
                                  for m in subset[1:]]
    return {"intent": "manufacturing", "function": "get_shift_analytics", "arguments": out,
            "context": "shift_split_followup"}


def metric_switch_followup(user_query: str, chat_history, has_date_expression: bool,
                           mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"And the downtime?" after an OEE answer: the same machine (or plant) and period, another metric."""
    q = user_query or ""
    if has_date_expression or mentions_machine or not _only_period_words(q):
        return None
    asked = _families(q)
    prev = _previous(chat_history)
    if len(asked) != 1 or not prev:
        return None
    target = next(iter(asked))
    if target == _FUNCTION_FAMILY.get(prev["function_name"]):
        return None
    scope = _scope_of(prev)
    args = prev.get("arguments") or {}
    if scope is None or not args.get("start_date"):
        return None
    dates = {k: args[k] for k in ("start_date", "end_date") if args.get(k)}
    if scope:
        function, extra = _FAMILY_FUNCTION.get(target, (None, {}))
    else:
        function, extra = _PLANT_FAMILY_FUNCTION.get(target), (
            {"calculation_method": "production_screen"} if target == "production" else {})
    if not function:
        return None
    return {"intent": "manufacturing", "function": function, "arguments": {**scope, **dates, **extra},
            "context": "metric_switch_followup"}


_STATUS_REFERENCE_RE = re.compile(r"\b(they|them|those|these|their|it|its|that|this|each|both|all\s+of\s+them)\b",
                                  re.I)


def status_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Why are they in alarm or offline?" after a current-status answer: the machines that answer listed (not the
    whole plant, not a request for a machine and a period), read again from the live status source."""
    q = user_query or ""
    if mentions_machine or not _STATUS_REFERENCE_RE.search(q):
        return None
    prev = _previous(chat_history)
    if not prev or prev.get("function_name") != "get_current_machine_status":
        return None
    raw = prev.get("raw_data") or {}
    rows = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return None
    wanted = set(raw.get("states") or [])
    if raw.get("filter") == "stopped":
        wanted = {"IDLE", "ALARM", "OFFLINE"}
    elif raw.get("filter") == "running":
        wanted = {"WORKING"}
    listed = [r.get("machine_id") for r in rows if isinstance(r, dict) and r.get("machine_id")
              and (not wanted or (r.get("status") == "SUCCESS" and r.get("state") in wanted))]
    if not listed:
        return None
    return {"intent": "manufacturing", "function": "get_current_machine_status",
            "arguments": {"machine_ids": listed}, "context": "status_followup"}


def _scalar_metrics(result: Dict[str, Any]) -> Dict[str, float]:
    raw = result.get("raw_data") or {}
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, value in data.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool) and key not in ("machine_id",):
            out[key] = value
    return out


def period_comparison(user_query: str, chat_history) -> Optional[Dict[str, Any]]:
    """Deterministic comparison of the two latest same-scope results with different periods."""
    if not _PERIOD_COMPARE_RE.search(user_query or ""):
        return None
    results = previous_results(chat_history, 4)
    if len(results) < 2:
        return None
    a, b = results[1], results[0]                     # older, newer
    args_a, args_b = a.get("arguments") or {}, b.get("arguments") or {}
    if a["function_name"] != b["function_name"] or _single_machine(args_a) != _single_machine(args_b):
        return None
    period_a = (args_a.get("start_date"), args_a.get("end_date"))
    period_b = (args_b.get("start_date"), args_b.get("end_date"))
    if not all(period_a + period_b) or period_a == period_b:
        return None
    ma, mb = _scalar_metrics(a), _scalar_metrics(b)
    shared = [k for k in ma if k in mb]
    if not shared:
        return None
    rows = [{"metric": k, "period_1": ma[k], "period_2": mb[k],
             "difference": round(mb[k] - ma[k], 4)} for k in shared]
    return {"function_name": b["function_name"], "machine_id": _single_machine(args_b),
            "period_1": {"start_date": period_a[0], "end_date": period_a[1]},
            "period_2": {"start_date": period_b[0], "end_date": period_b[1]},
            "rows": rows,
            "states": [str((a.get("raw_data") or {}).get("state") or ""), str((b.get("raw_data") or {}).get("state") or "")]}


# ---- follow-ups found by the 23 Nov 2026 routing probe (scripts/e2e/question_bank_extra.json): the LLM Router got
# only one of 13 right ("which measure?", "machine-wise or plant-wide?", or "outside my focus") ----------------------
def _discussed_set(prev: Dict[str, Any]) -> List[str]:
    """Machines a previous answer covered as a named set: a ranking among chosen machines, or a comparison. A ranking
    of every machine the user may see is no such set ("the same" then still means the machine ranked first)."""
    args = prev.get("arguments") or {}
    if prev.get("function_name") == "rank_machines_by_metric":
        data = (prev.get("raw_data") or {}).get("data") or {}
        if data.get("scope") != "subset":
            return []
        ids = list(dict.fromkeys(m for m in data.get("scope_machine_ids") or [] if m))
        ranked = [r.get("machine_id") for r in data.get("ranking") or [] if isinstance(r, dict)]
        # in the ranking's own order (the machine ranked first comes first); any machine it did not list stays last
        return sorted(ids, key=lambda m: ranked.index(m) if m in ranked else len(ranked))
    if args.get("all_authorized_machines"):
        return []
    ids = [m for m in args.get("machine_ids") or [] if m]
    return list(dict.fromkeys(ids)) if len(ids) >= 2 else []


def _ranked_first(prev: Dict[str, Any]) -> Optional[str]:
    """Machine ranked first in a previous ranking answer, or None."""
    data = (prev.get("raw_data") or {}).get("data") or {}
    top = data.get("top") or next(iter(data.get("ranking") or []), None)
    return top.get("machine_id") if isinstance(top, dict) else None


_PUNCTUATION = "?,.!;:\"'()"


def _words_besides(query: str, extra_words=(), extract=None) -> bool:
    """True when the message holds nothing but follow-up filler, period/metric words, `extra_words` and (when
    `extract` is given) machine names."""
    words = []
    for token in (query or "").split():
        bare = token.strip(_PUNCTUATION)
        if extract is not None and bare and extract(bare, allow_fallback_span=False):
            continue
        words.append(bare)
    extra = {w.casefold() for w in extra_words}
    return _only_period_words(" ".join(w for w in words if w.casefold() not in extra))


_COMPARE_WORD_RE = re.compile(r"\b(compare|comparison|versus|vs\.?|against)\b", re.I)


def machine_switch_followup(user_query: str, chat_history, mentioned_ids, has_date_expression: bool,
                            extract) -> Optional[Dict[str, Any]]:
    """"What about VTL-4?", "same for TC-28", "show the same for VC-38": the previous one-machine analysis (same
    measure, same period unless a new one is named) for another machine."""
    q = user_query or ""
    ids = list(dict.fromkeys(mentioned_ids or []))
    if len(ids) != 1 or _PLANT_SCOPE_RE.search(q) or _COMPARE_WORD_RE.search(q):
        return None
    prev = _previous(chat_history)
    args = (prev or {}).get("arguments") or {}
    if not prev or not args.get("machine_id") or args["machine_id"] == ids[0]:
        return None
    asked = _families(q)
    if asked and asked != {_FUNCTION_FAMILY.get(prev["function_name"])}:
        return None                                  # another measure named: a question of its own
    if not _words_besides(q, extract=extract):
        return None
    keep = {k: v for k, v in args.items() if v not in (None, "", [])
            and not (has_date_expression and k in ("start_date", "end_date"))}
    return {"intent": "manufacturing", "function": prev["function_name"], "arguments": {**keep, "machine_id": ids[0]},
            "context": "machine_switch_followup"}


_COMPARE_BOTH_RE = re.compile(r"\bcompare\s+(?:both|them|the\s+two|these\s+two|those\s+two)\b", re.I)
_RANK_METRIC = {"production": "production", "oee": "oee", "downtime": "downtime", "rejection": "rejection",
                "setup": "setup", "alarm": "alarms"}


def machine_comparison_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Compare both" / "compare them" after the same measure for two machines: those two machines, the newer
    answer's period."""
    q = user_query or ""
    if mentions_machine or not _COMPARE_BOTH_RE.search(q):
        return None
    if not _words_besides(q, extra_words=("compare", "both", "them", "two", "machines")):
        return None
    results = previous_results(chat_history, 2)
    if len(results) < 2:
        return None
    newer, older = results
    a, b = older.get("arguments") or {}, newer.get("arguments") or {}
    family = _FUNCTION_FAMILY.get(newer["function_name"])
    if not family or family != _FUNCTION_FAMILY.get(older["function_name"]):
        return None
    ma, mb = _single_machine(a), _single_machine(b)
    if not ma or not mb or ma == mb:
        return None
    dates = {k: b[k] for k in ("start_date", "end_date") if b.get(k)}
    ids = [ma, mb]
    if family == "production":
        return {"intent": "manufacturing", "function": "get_production_summary",
                "arguments": {"machine_ids": ids, **dates, "calculation_method": "production_screen"},
                "context": "machine_comparison_followup"}
    if family in ("alarm", "setup", "rejection"):        # as "compare alarms of A and B" (llm/analytics_patterns.py)
        return {"intent": "manufacturing", "function": "rank_machines_by_metric",
                "arguments": {"metric": _RANK_METRIC[family], "order": "desc", "machine_ids": ids, **dates},
                "context": "machine_comparison_followup"}
    return {"intent": "manufacturing", "function": "compare_machine_analytics",
            "arguments": {"machine_ids": ids, **dates}, "context": "machine_comparison_followup"}


_WHICH_ONE_RE = re.compile(r"\bwhich\s+(?:one|machine|of\s+(?:them|these|those))\b.{0,30}?"
                           r"\b(highest|most|best|top|lowest|least|worst|fewest)\b", re.I)
_WHICH_ONE_WORDS = ("which", "one", "machine", "of", "them", "has", "had", "did", "the", "highest", "most", "best",
                    "top", "lowest", "least", "worst", "fewest")
_RANK_WORD_RE = re.compile(r"\b(highest|most|best|top|lowest|least|worst|fewest)\b", re.I)
# "among them which has the highest downtime", "which of these had the most rejections for the same time"
_AMONG_WORDS = _WHICH_ONE_WORDS + ("among", "between", "these", "those", "both", "machines", "same", "time", "date",
                                   "period", "for", "in", "during", "is", "was", "were", "have")


def ranking_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Which one is the highest?" after an answer covering several machines: those machines ranked by that
    answer's measure (or the measure named), same period."""
    q = user_query or ""
    m = _WHICH_ONE_RE.search(q)
    if m and not _words_besides(q, extra_words=_WHICH_ONE_WORDS):
        m = None
    if not m and is_plural_reference(q) and _words_besides(q, extra_words=_AMONG_WORDS):
        m = _RANK_WORD_RE.search(q)
    if not m or mentions_machine:
        return None
    prev = _previous(chat_history)
    if not prev:
        return None
    args = prev.get("arguments") or {}
    machines = list(args.get("machine_ids") or [])
    if len(machines) < 2 and prev["function_name"] not in _PLANT_FUNCTIONS:
        # one machine per answer so far: the machines discussed one at a time ("which one is highest?")
        machines = referenced_machines(chat_history) or []
        if len(machines) < 2:
            return None
    asked = _families(q)
    family = next(iter(asked)) if len(asked) == 1 else _FUNCTION_FAMILY.get(prev["function_name"])
    metric = _RANK_METRIC.get(family)
    if family == "oee" and args.get("requested_metric") in ("availability", "performance", "quality"):
        metric = args["requested_metric"]
    if not metric:
        return None
    lowest = m.group(1).lower() in ("lowest", "least", "worst", "fewest")
    out = {"metric": metric, "order": "asc" if lowest else "desc",
           **{k: args[k] for k in ("start_date", "end_date") if args.get(k)}}
    if machines:
        out["machine_ids"] = machines
    return {"intent": "manufacturing", "function": "rank_machines_by_metric", "arguments": out,
            "context": "ranking_followup"}


_WHY_RE = re.compile(r"^\s*(?:and\s+|but\s+|so\s+)?why\b", re.I)
_WHY_WORDS = ("why", "so", "low", "high", "bad", "poor", "little", "much", "drop", "dropped", "down", "lower",
              "higher", "worse", "did", "does", "has")


def why_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Why so low?" / "why is it so bad" after one machine's OEE, production or downtime: the investigation of that
    machine and period."""
    q = user_query or ""
    if not _WHY_RE.search(q) or mentions_machine or not _words_besides(q, extra_words=_WHY_WORDS):
        return None
    prev = _previous(chat_history)
    args = (prev or {}).get("arguments") or {}
    family = _FUNCTION_FAMILY.get((prev or {}).get("function_name"))
    if (prev or {}).get("function_name") == "get_shift_analytics":       # "show it by shift" -> "why so low"
        family = "oee" if args.get("metric") in ("oee", "availability", "performance", "quality") else args.get("metric")
    if not prev or not args.get("machine_id") or family not in ("oee", "production", "downtime"):
        return None
    return {"intent": "manufacturing", "function": "investigate_machine_performance",
            "arguments": {"machine_id": args["machine_id"],
                          **{k: args[k] for k in ("start_date", "end_date") if args.get(k)}},
            "context": "why_followup"}


_DAILY_RE = re.compile(r"\b(daily|day[- ]?wise|by\s+day|per\s+day|each\s+day|day\s+by\s+day)\b", re.I)
_TREND_FAMILIES = {"production": "production", "oee": "oee", "downtime": "downtime", "rejection": "rejection",
                   "setup": "setup"}


def daily_followup(user_query: str, chat_history, mentions_machine: bool) -> Optional[Dict[str, Any]]:
    """"Daily please" / "day by day" after one machine's analysis over a period: the per-day values of that measure
    (get_metric_trend), same machine and period. Alarm records have no per-day trend: left to the usual flow."""
    q = user_query or ""
    if not _DAILY_RE.search(q) or mentions_machine:
        return None
    if not _words_besides(q, extra_words=("daily", "wise", "by", "per", "each", "day")):
        return None
    prev = _previous(chat_history)
    args = (prev or {}).get("arguments") or {}
    if not prev or not args.get("machine_id") or not (args.get("start_date") and args.get("end_date")):
        return None
    metric = _TREND_FAMILIES.get(_FUNCTION_FAMILY.get(prev["function_name"]))
    if metric == "oee" and args.get("requested_metric") in ("availability", "performance", "quality"):
        metric = args["requested_metric"]
    if not metric:
        return None
    return {"intent": "manufacturing", "function": "get_metric_trend",
            "arguments": {"machine_id": args["machine_id"], "metric": metric, "granularity": "day",
                          "start_date": args["start_date"], "end_date": args["end_date"]},
            "context": "daily_followup"}
