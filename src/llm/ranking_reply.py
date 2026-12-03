"""Ranking answers (rank_machines_by_metric): value formatting, the deterministic ranking reply and its grounded
response call."""
from __future__ import annotations

import logging
import re
from llm.llm_handler import RESPONSE_OPTIONS
from llm.pipeline_log import _pipeline_set
from llm.pipeline_log import _stage
from llm.reply_text import _finalize_complete_summary
from llm.reply_text import _parse_combined_reply
from llm.reply_text import _sanitize_summary
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

# DETERMINISTIC RANKING REPLY (no LLM call)
# rank_machines_by_metric's backend result already IS the answer: the
# winner (or the requested top-N list) has already been sorted and
# selected by SQL/Python, never by an LLM. Formatting it directly here -
# instead of sending it through generate_response()'s single LLM call
# like every other function - means:
#   1. the reply can never invent a value or discuss an unrelated metric
#      (there is no LLM in the loop to do that), and
#   2. this query type skips the entire Response LLM stage, which is the
#      single largest per-request latency cost in the whole pipeline.

_RANKING_METRIC_LABELS = {
    "downtime": "downtime",
    "production": "production",
    "rejection": "rejected quantity",
    "rejection_rate": "rejection rate",
    "availability": "availability",
    "performance": "performance",
    "quality": "quality",
    "oee": "OEE",
    "alarms": "alarm notifications",
    "setup": "setup time",
}

_RANKING_METRIC_UNITS = {
    "downtime": "minutes",
    "production": "units",
    "rejection": "units",
    "rejection_rate": "%",
    "availability": "%",
    "performance": "%",
    "quality": "%",
    "oee": "%",
    "alarms": "alarm records",
    "setup": "minutes",
}

_ORDINAL_LABELS = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th"}


def _format_ranking_value(metric, value):
    unit = _RANKING_METRIC_UNITS.get(metric, "")
    if unit == "%":
        return f"{value:.2f}%"
    try:
        text = f"{value:,.0f}"
    except (TypeError, ValueError):
        return str(value)
    if unit == "minutes":
        return f"{text} minutes ({value / 60:,.2f} h)"
    return f"{text} {unit}" if unit else text


def _format_ranking_reply(data):
    text = _format_ranking_reply_core(data)
    for key in ("metric_note", "ranking_scope_note", "partial_coverage_note", "excluded_note"):
        note = data.get(key)
        if note and data.get("coverage_complete") is not False and data.get("ranking"):
            text += "\n" + note
    return text


def _format_ranking_reply_core(data):
    metric = data.get("metric", "")
    order = data.get("order", "desc")
    ranking = data.get("ranking") or []
    requested_limit = data.get("requested_limit")
    rank_requests = data.get("rank_requests")
    scope = data.get("scope", "plant")
    label = _RANKING_METRIC_LABELS.get(metric, metric)

    if data.get("coverage_complete") is False:
        lines = [f"A definitive {label} ranking cannot be established: some machines have values over only part "
                 "of the period, so totals are not directly comparable."]
        if ranking:
            lines.append(f"{label[0].upper() + label[1:]} by machine (* = value over recorded data only; gaps are "
                         "not counted as zero):")
            lines.extend(f"- {row['machine_id']} ({row['machine_name']}){' *' if row.get('partial_coverage') else ''}: "
                         f"{_format_ranking_value(metric, row['value'])}" for row in ranking)
        excluded = data.get("excluded_machines") or {}
        no_history = set(data.get("machines_without_history") or [])
        shown = {m: r for m, r in excluded.items() if m not in no_history}
        if shown:
            lines.append("Machines without an established value:")
            lines.extend(f"- {mid}: {reason}" for mid, reason in sorted(shown.items())[:10])
        if no_history:
            lines.append(f"{len(no_history)} configured machine(s) have no recorded data in this period.")
        for key in ("metric_note",):
            if data.get(key):
                lines.append(data[key])
        return "\n".join(lines)

    if not ranking:
        return f"No data is available to rank machines by {label}."

    # Grounding note: a subset ranking must never read like a plant-wide
    # one - the backend already restricted the candidate pool (contextual
    # "among them" follow-up and/or authorization), so the reply says so
    # explicitly rather than implying every machine was considered.
    scope_note = " among the referenced machines" if scope == "subset" else ""

    # Arbitrary rank positions ("second highest", "third lowest", or
    # several requested positions in one query) - each entry was already
    # computed by the backend; this only renders the values it returned,
    # never recomputing or reordering them itself.
    if rank_requests:
        lines = []
        for entry in rank_requests:
            position = entry.get("position", 1)
            superlative = "lowest" if entry.get("order") == "asc" else "highest"
            ordinal = _ORDINAL_LABELS.get(position, f"{position}th")
            if entry.get("error"):
                lines.append(f"{ordinal}-{superlative} {label}{scope_note}: {entry['error']}.")
                continue
            lines.append(
                f"{ordinal}-{superlative} {label}{scope_note}: {entry['machine_id']} "
                f"({entry['machine_name']}) at {_format_ranking_value(metric, entry['value'])}"
            )
        return "\n".join(lines)

    superlative = "lowest" if order == "asc" else "highest"
    top = ranking[0]
    top_line = (
        f"{top['machine_id']} ({top['machine_name']}) has the {superlative} "
        f"{label}{scope_note} at {_format_ranking_value(metric, top['value'])}"
    )

    if requested_limit and requested_limit > 1:
        direction = "lowest to highest" if order == "asc" else "highest to lowest"
        lines = [f"Top {min(requested_limit, len(ranking))} machines by {label}{scope_note} ({direction}):"]
        for i, row in enumerate(ranking[:requested_limit], start=1):
            lines.append(
                f"{i}. {row['machine_id']} ({row['machine_name']}) - "
                f"{_format_ranking_value(metric, row['value'])}"
            )
        return "\n".join(lines)

    if len(ranking) > 1:
        runner_up = ranking[1]
        tied = [row for row in ranking if row.get("value") == top.get("value")]
        if len(tied) > 1:
            names = ", ".join(f"{row['machine_id']} ({row['machine_name']})" for row in tied[:10])
            return (f"{len(tied)} machines share the {superlative} {label}{scope_note} at "
                    f"{_format_ranking_value(metric, top['value'])}: {names}.")
        return (
            f"{top_line}, compared with {runner_up['machine_id']} at "
            f"{_format_ranking_value(metric, runner_up['value'])}."
        )

    return top_line + "."


# RANKING RESPONSE - section 18: ONE Response LLM call producing BOTH the
# natural-language ranking answer AND its grounded recommendation, same
# as every other function's generate_response()/generate_multi_response()
# call - never a deterministic-answer-plus-separate-recommendation-only-
# call split. The ranking VALUES themselves are still 100% deterministic
# and are never recomputed, reordered, or invented by this call - only
# the natural-language explanation of those already-computed values (the
# "answer") and the recommendation are LLM-generated, exactly the same
# division of responsibility every other analytics function already has
# between its deterministic backend and its one Response LLM call.

_RANKING_GROUNDING_RULE = (
    "The ranking result above was already computed by the backend and must never be recomputed, "
    "reordered, added to, or subtracted from - state the SAME machine ID(s), name(s), and value(s) shown "
    "above, exactly as given (do not round, convert units, or substitute a different figure), and never "
    "mention a machine that isn't listed above. If several rank positions are shown, cover every one of "
    "them, in the order shown."
)


def _ranking_summary(data, user_query=""):
    """The ranking statement shown to the user: the question-aware deterministic answer (coverage-aware, machine
    names, one limitations section). Falls back to the previous fixed wording if it cannot be built."""
    try:
        from llm import answer_builder as ab
        text = ab.ranking_answer(data, user_query, _core()._machine_name_only)
        if text:
            return text
    except Exception:
        logging.getLogger(__name__).exception("ranking answer could not be built")
    return _format_ranking_reply(data)


def generate_ranking_response(data, user_query="", on_token=None):
    """
    The single LLM call made for a completed rank_machines_by_metric
    result - identical role and call budget to generate_response() for
    every other function (see that function's own docstring), just with
    its own grounding rule for numeric fidelity. data is the exact
    dict rank_machines_by_metric returned; this function only explains
    it, it never recalculates a ranking value itself.

    Returns (summary, recommendations) via the same _parse_combined_reply
    every other Response LLM call already uses, so both the answer and
    the recommendation come out of this ONE inference call - never a
    second, recommendation-only call.
    """
    if data.get("coverage_complete") is False:
        # Do not ask the response model to name a winner when eligible values
        # cover only a subset of the requested ranking scope.
        return _ranking_summary(data, user_query), []

    ranking = data.get("ranking") or []
    rank_requests = data.get("rank_requests")
    if not ranking and not rank_requests:
        # Nothing to explain or recommend - the deterministic "no data"
        # message needs no LLM call at all.
        return _ranking_summary(data, user_query), []

    facts = _ranking_facts_for_prompt(data)
    question = user_query or "Ranking request"
    prompt = f"""You are a manufacturing engineer answering a concise ranking question about machine performance. {_core()._NO_JARGON_RULE} {_core()._NATURAL_TONE_RULE}

Question: {question}
Ranking result (already computed by the backend):
{facts}

Write exactly two compact parts:
1. One or two short factual sentences answering the user's ranking question. Name the requested machine and value. Do NOT print the full 10-machine ranking unless the user explicitly asked for a full ranking or top-N list.
2. Add a new line reading exactly "Recommendation:" followed by exactly one short, actionable sentence grounded in the figures above.
Keep the entire response under 120 words. Do not add any other headings or numbered lists. {_RANKING_GROUNDING_RULE} {_core()._ANALYSIS_FACTUAL_RULE}

Response:"""

    try:
        with _stage("Prompt creation (ranking response)", pipeline_key="Prompt Creation"):
            pass  # prompt already built above; stage kept for consistent pipeline timing breakdown
        with _stage("Response LLM", pipeline_key="Response LLM"):
            reply = _core().ask_llm(prompt, label="Response (ranking)", on_token=on_token, options=RESPONSE_OPTIONS)
    except Exception as exc:
        _pipeline_set(errors=str(exc))
        # Deterministic fallback if the LLM is unavailable - the exact
        # ranking values are still shown, just without natural-language
        # framing or a recommendation. No recommendation is fabricated
        # to fill the gap (absence beats invention, same as every other
        # function's failure path).
        return _ranking_summary(data, user_query), []

    with _stage("Response parsing", pipeline_key="Response Parsing"):
        summary, recommendations = _parse_combined_reply(reply)

    if not summary:
        summary = _ranking_summary(data, user_query)
    else:
        summary = _finalize_complete_summary(summary) or summary
    # The ranking statement itself is always the backend's exact wording (values, units, partial-coverage and
    # scope notes). The LLM reply was observed to mislabel units ("26,418 units" for downtime minutes) and to
    # call a rejected-quantity ranking a "rejection rate". Its recommendation is kept.
    if summary and (_ranking_unit_mismatch(summary, data)
                    or _core()._ungrounded_reply_numbers(summary, data, user_query)):
        _pipeline_set(errors="ranking wording replaced: wrong unit or ungrounded number")
    if recommendations and _core()._ungrounded_reply_numbers(" ".join(recommendations), data, user_query):
        recommendations = []                   # a recommendation quoting figures the backend did not return
    from llm.claim_guard import unsupported_claims
    recommendations = [r for r in recommendations or [] if not unsupported_claims(r, facts, user_query)]
    summary = _ranking_summary(data, user_query)
    summary = _sanitize_summary(summary)
    return summary, recommendations


_UNIT_WORDS = {"units": r"units?|parts?|pieces?", "minutes": r"minutes?|mins?", "%": r"%|percent",
               "alarm records": r"alarm\s+records?|records?|alarms?|notifications?"}


def _ranking_unit_mismatch(summary, data):
    """True when a ranked value appears in the reply followed by a unit other than the metric's own."""
    expected = _RANKING_METRIC_UNITS.get(str(data.get("metric") or ""))
    if not expected:
        return False
    if (data.get("ranking") and expected != "%"
            and not re.search(r"\b(?:" + _UNIT_WORDS.get(expected, re.escape(expected)) + r")\b", summary, re.I)):
        return True                       # values stated without their unit ("26,418." for downtime minutes)
    wrong = "|".join(p for u, p in _UNIT_WORDS.items() if u != expected)
    if expected == "minutes":
        wrong += r"|hours?|hrs?|seconds?"
    for row in data.get("ranking") or []:
        value = row.get("value")
        if value is None:
            continue
        for shown in {f"{value:,}" if isinstance(value, (int, float)) else str(value), str(value)}:
            if re.search(re.escape(shown) + r"\s*(?:" + wrong + r")\b", summary, re.I):
                return True
    return False


def _ranking_facts_for_prompt(data):
    """
    Compact, plain-text rendering of the SAME structured ranking result
    _format_ranking_reply renders for the user - metric, scope, and
    either the ordered ranking (or requested rank positions) with their
    already-computed values. This is the only ranking-related content
    ever shown to an LLM; the ranking itself is never recomputed from
    raw rows.
    """
    metric = data.get("metric", "")
    label = _RANKING_METRIC_LABELS.get(metric, metric)
    order = data.get("order", "desc")
    scope = data.get("scope", "plant")
    scope_ids = data.get("scope_machine_ids") or []
    ranking = data.get("ranking") or []
    rank_requests = data.get("rank_requests")

    lines = [f"Metric: {label}"]
    if scope == "subset" and scope_ids:
        lines.append(f"Scope: restricted to {', '.join(scope_ids)} (not plant-wide)")
    else:
        lines.append("Scope: plant-wide (every authorized machine with data in range)")

    if rank_requests:
        for entry in rank_requests:
            position = entry.get("position", 1)
            superlative = "lowest" if entry.get("order") == "asc" else "highest"
            ordinal = _ORDINAL_LABELS.get(position, f"{position}th")
            if entry.get("error"):
                lines.append(f"{ordinal}-{superlative} {label}: {entry['error']}")
            else:
                lines.append(
                    f"{ordinal}-{superlative} {label}: {entry['machine_id']} "
                    f"({entry['machine_name']}) = {_format_ranking_value(metric, entry['value'])}"
                )
    else:
        direction = "highest to lowest" if order == "desc" else "lowest to highest"
        lines.append(f"Ranking ({direction}):")
        for i, row in enumerate(ranking[:10], start=1):
            lines.append(
                f"{i}. {row['machine_id']} ({row['machine_name']}) = "
                f"{_format_ranking_value(metric, row['value'])}"
            )

    return "\n".join(lines)
