"""The prompt for the single response call after an analysis: tone and factual rules, the answer style per question
intent and the time-scope wording."""
from __future__ import annotations

import re
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

# Response prompt building. Shared, reused instruction fragments instead of
# repeating similar paragraphs in every branch below - the goal is a
# short, function-specific prompt per request (not one large generic
# prompt), while keeping the wording identical everywhere so style stays
# consistent across analytics types.

_NO_JARGON_RULE = (
    "Use ONLY the data below - never guess, estimate, or add anything not listed. "
    "No function/API/field/database names or other internal terms - plain manufacturing language only."
)

_NATURAL_TONE_RULE = (
    "Answer the question first, in your own words, then briefly explain what the result means - "
    "don't just restate the numbers back and don't echo the question's own wording; sound like a "
    "manufacturing engineer talking a colleague through it, not a report. "
    'Speak about the plant and its machines, never as part of it: write "The plant produced..." or '
    '"the machine produced...", never "we", "our" or "us".'
)

# DETERMINISTIC INTENT DETECTION
# Three response wordings are possible: a literal "Yes."/"No." opener for
# a genuine yes/no question, a natural informational answer, or concise
# advice for a request that wants preventive/improvement suggestions
# rather than a verdict on whether servicing is needed. Which one applies
# is decided here, in code, from the raw query text - before the prompt
# is built - rather than left for the LLM to infer at generation time (the
# same "detect deterministically, then select the prompt/template" pattern
# already used for the routing-metric safety net in function_selector.py).

_ACTION_ADVICE_PATTERN = re.compile(
    r"\b(preventive\s+measures?|suggestions?|advice|tips?)\b"
    r"|\bhow\s+(?:can|do|does|should|might)\b.*\b(reduc\w*|improv\w*|prevent\w*|fix\w*|avoid\w*|lower\w*|decreas\w*|increas\w*)\b"
    r"|\bwhat\s+can\s+(?:i|we|be\s+done)\b",
    re.IGNORECASE,
)

_YES_NO_PATTERN = re.compile(
    r"^\s*(does|do|did|is|are|was|were|can|could|should|would|will|has|have|had)\b",
    re.IGNORECASE,
)

_EXPLICIT_ADVICE_REQUEST_PATTERN = re.compile(
    r"\b(suggest\w*|advice|tips?)\b"
    r"|\bhow\s+(?:can|do|does|should|might)\b"
    r"|\bwhat\s+can\s+(?:i|we|be\s+done)\b",
    re.IGNORECASE,
)


def _detect_query_intent(user_query):
    """
    Classify the user's query as "action_advice", "yes_no", or
    "information" (the default). Checked in that order so an
    advice-seeking phrasing that happens to start with a modal verb
    (e.g. "Can you suggest preventive measures for VC-9?") is still
    treated as a request for advice, not a yes/no question.

    Matches against a fuzzy-corrected copy of the query (see
    llm/entity_vocabulary.py) so a typo'd recommendation-type phrase
    ("preventve measures") is still recognized as an advice request.
    """
    if not user_query:
        return "information"
    from llm.entity_vocabulary import correct_query_terms
    corrected = correct_query_terms(user_query)
    if _YES_NO_PATTERN.search(user_query) and not _EXPLICIT_ADVICE_REQUEST_PATTERN.search(corrected):
        return "yes_no"
    if _ACTION_ADVICE_PATTERN.search(corrected):
        return "action_advice"
    if _YES_NO_PATTERN.search(corrected):
        return "yes_no"
    return "information"


_ANSWER_STYLE_COMMON_TAIL = (
    "2-3 short natural sentences. Never open with a label like \"Machine Health\", "
    '"Alert", "Issue", or "Status", and never just restate the raw fields '
    'as a list. Vary sentence openings - never start every reply with "The". Never just repeat '
    "the user's full question back verbatim (naturally working in a stated time scope, per below, "
    'is expected and is not "repeating the question").'
)

_ANSWER_STYLE_BY_INTENT = {
    "yes_no": (
        'Answer the question first - start with "Yes" or "No" - then briefly explain why using '
        f"the data. {_ANSWER_STYLE_COMMON_TAIL}"
    ),
    "action_advice": (
        "This is a request for advice on preventive measures, not a yes/no question - do not start "
        'with "Yes"/"No" and do not reframe it as asking whether servicing is needed. State only '
        "the relevant issue and its severity from the data - never propose, describe, or imply what "
        "action to take; any recommended action is shown separately by the application, not by you. "
        f"{_ANSWER_STYLE_COMMON_TAIL}"
    ),
    "information": (
        'Answer the question first - never start with "Yes" or "No" - then briefly explain using '
        f"the data. {_ANSWER_STYLE_COMMON_TAIL}"
    ),
}


def _answer_style_rule(user_query):
    return _ANSWER_STYLE_BY_INTENT[_detect_query_intent(user_query)]


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _split_sentences(text):
    return [s for s in _SENTENCE_SPLIT_RE.split((text or "").strip()) if s.strip()]


# ANALYSIS FUNCTIONS: FACTUAL ANALYSIS + ONE DYNAMIC RECOMMENDATION
# SECTION, BOTH FROM THE SAME SINGLE LLM CALL
# Product requirement: every successful manufacturing analytics query
# (OEE, availability, performance, quality, production, downtime,
# rejection, machine or plant-wide, single or multi-machine, comparisons)
# must end with 1-2 concise, data-driven recommendations - and they must
# never be a hardcoded per-metric mapping, since the same metric can be
# healthy in one query and poor in another. There is no backend rule
# table for these functions, so the already-running
# "Response" LLM call is the one place that has both the actual returned
# values and the ability to judge which of them deserve attention -
# _RECOMMENDATION_SECTION_RULE asks it to do exactly that, appended to
# the same prompt as the analysis instead of a second generation call.

_ANALYSIS_FACTUAL_RULE = (
    "In the analysis itself, be strictly factual and objective: state only the metrics, trends, and "
    "observations the data above directly supports - save any recommendation for the separate "
    "Recommendation section described below, never inside the analysis."
)

_RECOMMENDATION_SECTION_RULE = (
    "After the analysis, add a new line reading exactly \"Recommendation:\" followed by 1-2 short, "
    "complete-sentence, actionable recommendations based only on the specific figures shown above - "
    "name whichever metric(s) or machine(s) most deserve attention given their actual values, or, if "
    "every figure shown looks healthy, recommend maintaining current practices. Never give a generic "
    "recommendation that isn't tied to the actual numbers above, and never reuse the same wording for "
    "different data."
)

_MACHINE_REF_RULE = (
    'refer to it exactly as shown on its "Machine:" line above (its configured name, exactly as written there) - '
    "never a name not shown there, never reuse one machine's name for another, and never add an internal "
    "machine ID that is not shown there"
)

# TIME SCOPE ACKNOWLEDGMENT
# If the user's own words named a time scope ("complete dataset", "from
# April to May", "last month", an explicit custom range, etc), the reply
# must naturally work that exact phrase into its opening sentence instead
# of silently answering as if no scope was mentioned - "Based on the
# complete dataset, ..." / "...from April to May was..." / "...for last
# month indicates...".
# _detect_time_scope_phrase() is a display-only signal, same "cosmetic,
# post-routing hint" pattern as detect_requested_oee_metric() in
# function_selector.py: it never changes which dates are actually queried
# (date_resolver.py, already run earlier in the pipeline, remains the only
# source of truth for that) and it never invents a scope - it can only
# return a substring of what the user actually typed, or the one fixed,
# non-invented label "the complete dataset". When no scope phrase is
# recognized, no instruction is added at all, so the model is never
# pushed to reference a time scope the user didn't state.

_MONTH_NAMES = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)

_FULL_DATASET_PATTERN = re.compile(
    r"\b(?:complete|entire|whole|full)\s+dataset\b", re.IGNORECASE
)

_EXPLICIT_DATE_RANGE_PATTERN = re.compile(
    r"\bfrom\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+(?:to|through|until)\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\b"
    r"|\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+(?:to|through|until)\s+\d{4}[-/]\d{1,2}[-/]\d{1,2}\b",
    re.IGNORECASE,
)

_MONTH_RANGE_PATTERN = re.compile(
    rf"\b(?:from\s+)?(?:{_MONTH_NAMES})\b(?:\s+\d{{1,2}})?(?:,?\s*\d{{4}})?"
    rf"\s+(?:to|through|until|-|–)\s+"
    rf"(?:{_MONTH_NAMES})\b(?:\s+\d{{1,2}})?(?:,?\s*\d{{4}})?",
    re.IGNORECASE,
)

_RELATIVE_PERIOD_PATTERN = re.compile(
    r"\b(?:last|this|past)\s+(?:week|month|quarter|year)\b|\byesterday\b|\btoday\b",
    re.IGNORECASE,
)

_SINGLE_MONTH_PATTERN = re.compile(
    rf"\b(?:in|for|during)\s+(?:{_MONTH_NAMES})\b(?:\s*,?\s*\d{{4}})?", re.IGNORECASE
)

_TIME_SCOPE_PATTERNS = (
    _EXPLICIT_DATE_RANGE_PATTERN,
    _MONTH_RANGE_PATTERN,
    _RELATIVE_PERIOD_PATTERN,
    _SINGLE_MONTH_PATTERN,
)


def _detect_time_scope_phrase(user_query):
    """
    Return the exact phrase (the user's own words) describing the
    requested time scope, or None if the query doesn't name one.
    """
    if not user_query:
        return None

    if _FULL_DATASET_PATTERN.search(user_query):
        return "the complete dataset"

    for pattern in _TIME_SCOPE_PATTERNS:
        match = pattern.search(user_query)
        if match:
            return match.group(0).strip()

    return None


_LEADING_PREPOSITION_PATTERN = re.compile(r"^(?:from|in|during|for)\s+", re.IGNORECASE)


def _time_scope_rule(user_query, override_phrase=None):
    """
    Build the (possibly empty) response-prompt fragment instructing the
    model to acknowledge the time-scope phrase. Empty string when no
    scope phrase was detected and no override_phrase was given, so
    branches that interpolate this never add stray whitespace/instructions
    for a scope-free query.

    override_phrase lets a caller supply a phrase that isn't literally in
    the user's text but is still accurate - e.g. "the complete dataset" for
    an undated total-production question, the one fixed, non-invented label
    for what actually got queried (see _apply_undated_period_default).
    """
    phrase = override_phrase or _detect_time_scope_phrase(user_query)
    if not phrase:
        return ""
    # Strip a leading preposition ONLY for the "Based on .../for ..."
    # worked examples below, so they still read naturally when the
    # detected phrase already starts with one (e.g. "from April to May"
    # would otherwise produce "Based on from April to May"). The
    # instruction itself still quotes the phrase exactly as the user
    # typed it - this only affects the two example sentences.
    bare = _LEADING_PREPOSITION_PATTERN.sub("", phrase)
    return (
        f' The user specified this time scope: "{phrase}". Naturally work that exact phrase '
        f'into your opening sentence (e.g. "Based on {bare}, ...", "...for {bare}...", or '
        f'"...{phrase} was...") - never omit it, invent a different one, or use a vague '
        f'substitute like "the selected period" instead.'
    )


def _build_response_prompt(function_name, compact_text, user_query, requested_metric):
    """
    Build the ONE prompt sent to the LLM for a request. Only the trimmed,
    already-compacted analytics relevant to this request are included -
    never the schema, function definitions, full database rows, or other
    unused metadata. Each function family (compare /
    plant-wide / machine-specific) gets its own short, targeted template
    instead of one large generic prompt with every case's instructions
    stacked into it.
    """
    question = _core()._natural_question(function_name, user_query)
    time_scope_note = _time_scope_rule(user_query)
    answer_style_rule = _answer_style_rule(user_query)

    if function_name == "compare_machine_analytics":
        return f"""You are a manufacturing engineer explaining a machine comparison to a production manager. {_NO_JARGON_RULE} {_NATURAL_TONE_RULE}

Question: {question}
Data for the compared machines:
{compact_text}

Name the metric(s) compared and each machine's value ({_MACHINE_REF_RULE}), and say which machine(s) performed best and worst - or that they're essentially tied if the values are close (this may be 2, 3, or more machines - cover every one shown above, never only the first two). {answer_style_rule}{time_scope_note} {_ANALYSIS_FACTUAL_RULE} {_RECOMMENDATION_SECTION_RULE}

Response:"""

    scope_note = (
        f"Answer only about {requested_metric}; ignore the other OEE components below.\n"
        if requested_metric else ""
    )

    if function_name in _core()._PLANT_WIDE_ANALYTICS_FUNCTIONS:
        # Plant-wide data has no per-machine breakdown at all, so the
        # model must never name/invent an individual machine (a small
        # model asked to "refer to it by name" with no machine present
        # has been observed to fabricate one) - a dedicated instruction
        # for that, instead of the generic machine-referencing rule.
        return f"""You are a manufacturing engineer explaining plant-wide results to a production manager. {_NO_JARGON_RULE} {_NATURAL_TONE_RULE}

Question: {question}
{scope_note}Plant-wide data (aggregated across all machines, no single machine here):
{compact_text}

Explain what the numbers mean for overall plant performance - never mention, name, or invent any individual machine; refer only to "the plant" or "plant-wide performance". {answer_style_rule}{time_scope_note} {_ANALYSIS_FACTUAL_RULE} {_RECOMMENDATION_SECTION_RULE}

Response:"""

    return f"""You are a manufacturing engineer explaining results to a production manager. {_NO_JARGON_RULE} {_NATURAL_TONE_RULE}

Question: {question}
{scope_note}Data:
{compact_text}

Explain what the numbers mean for machine health/performance (if a machine is named, {_MACHINE_REF_RULE}). {answer_style_rule}{time_scope_note} {_ANALYSIS_FACTUAL_RULE} {_RECOMMENDATION_SECTION_RULE}

Response:"""
