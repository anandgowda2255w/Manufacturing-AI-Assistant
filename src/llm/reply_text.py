"""Cleaning model-written text: recommendation lists, combined summary/recommendation replies, banned phrases
and cut-off sentences."""
from __future__ import annotations

import re
from llm.function_selector import _WHY_PATTERN
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

_SENTENCE_END_RE = re.compile(r'[.!?]["\')\]]?$')

# Words a genuine, complete recommendation almost never ends on - a
# generation cut off by the token cap overwhelmingly stops mid-phrase on
# one of these ("...inspection of the", "...leaks and pressure loss to")
# rather than naturally. Used only to catch truncation that slipped
# through without trailing punctuation; a real short line ending on an
# ordinary word is left alone.
_DANGLING_LINE_ENDINGS = {
    "the", "a", "an", "to", "of", "for", "and", "or", "in", "on",
    "with", "by", "from", "as", "at", "is", "are", "was", "were",
    "this", "that", "these", "those", "its", "their", "if", "so",
}


def _is_complete_recommendation_line(line):
    """
    True if `line` reads as a finished sentence/phrase rather than a
    mid-word or mid-clause cutoff (e.g. a generation cut off by the
    num_predict cap - "Conduct a thorough inspection of the"). Used to
    drop truncated recommendations entirely rather than ever display one
    half-finished.
    """
    line = line.strip()
    if not line:
        return False
    if _SENTENCE_END_RE.search(line):
        return True
    words = line.split()
    last_word = re.sub(r"[^A-Za-z]", "", words[-1]).lower() if words else ""
    return last_word not in _DANGLING_LINE_ENDINGS


# Strips a leading list marker - "1.", "2)", "(1)" - so a numbered
# recommendation ("1. Address the high rejection rate on TC-28.") renders
# as clean prose in the UI pill instead of keeping its numeral prefix.
_LEADING_ENUM_RE = re.compile(r"^\(?\d+[.):]\s*")


def _parse_recommendation_reply(text):
    """
    Turn free text into up to 2 short, complete-sentence strings the UI
    renders as recommendation pills - never 3 (the UI/requirements cap is
    two). An empty/whitespace-only input means there is nothing
    meaningful to show, and is passed through as no recommendations -
    never a fallback message. Any line that looks like it was cut off
    mid-sentence (e.g. by hitting the generation token cap) is dropped
    rather than ever shown truncated - better to show one clean
    recommendation, or none, than a broken one.
    """
    text = (text or "").strip()
    if not text:
        return []

    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = _LEADING_ENUM_RE.sub("", line)
        line = line.strip(" -•\t*")
        if line:
            lines.append(line)
    complete_lines = [line for line in lines if _is_complete_recommendation_line(line)]
    return complete_lines[:2]


# Matches a "Recommendation" / "Recommendations" heading regardless of
# Matches a "Recommendation" / "Recommendations" heading regardless of
# markdown emphasis (**Recommendation**) or trailing colon, requiring it to be
# at the start of the text or on a new line so mentions within sentences aren't mistaken for headers.
_RECOMMENDATION_HEADING_RE = re.compile(
    r"(?:\n|^)\s*(?:#+\s*)?\*{0,2}\s*recommendations?\b\*{0,2}\s*:?",
    re.IGNORECASE,
)
# Strips a leading "Executive Summary" / "Summary" / "Answer" / "Response" heading from the first
# section so it isn't shown twice (once as a heading, once inline).
_SUMMARY_HEADING_RE = re.compile(
    r"^\*{0,2}\s*(executive\s+summary|summary|answer|response)\s*\*{0,2}\s*:?\s*",
    re.IGNORECASE,
)


def _parse_combined_reply(text):
    """
    Split the single LLM response into (reply_text, recommendation_pills).

    The prompt asks the model to structure its answer as:

        Executive Summary
        ...
        Key Findings
        - ...
        Recommendation
        - up to 3 short lines, or the section omitted entirely

    This is the only place a raw LLM reply is parsed into the two pieces
    the frontend renders (chat bubble text + recommendation pills) - both
    come from the exact same single inference call.
    """
    text = (text or "").strip()
    if not text:
        return "", []

    matches = list(_RECOMMENDATION_HEADING_RE.finditer(text))
    if matches:
        last = matches[-1]
        summary_part, rec_part = text[:last.start()].strip(), text[last.end():].strip()
        if not summary_part and rec_part:
            summary_part = rec_part
            rec_part = ""
    else:
        summary_part, rec_part = text, ""

    summary_part = _SUMMARY_HEADING_RE.sub("", summary_part, count=1).strip()
    return summary_part, _parse_recommendation_reply(rec_part)


# BANNED-WORD SAFETY NET FOR THE SUMMARY
# _FACTUAL_ONLY_RULE above already instructs the model never to use these
# words, but it is still a probabilistic local model - this is a cheap,
# deterministic scrub applied to the final summary text only (never to
# the rule-engine recommendations, which are allowed to use this exact
# vocabulary since they ARE the recommendation) so a stray "should"/
# "recommend"/etc that slips through generation can never reach the user.

_BANNED_SUMMARY_PHRASES = [
    re.compile(r"\bneeds\s+attention\b", re.IGNORECASE),
    re.compile(r"\bimmediate\s+action\b", re.IGNORECASE),
    re.compile(r"\bpreventive\s+maintenance\b", re.IGNORECASE),
    re.compile(r"\boperational\s+issues?\b", re.IGNORECASE),
    re.compile(r"\bmachine\s+health\b", re.IGNORECASE),
    re.compile(r"\bbelow\s+optimal\b", re.IGNORECASE),
    re.compile(r"\bpoor\s+condition\b", re.IGNORECASE),
]

_BANNED_SUMMARY_WORDS = [
    "should", "recommend", "recommended", "recommends", "recommendation", "recommendations",
    "suggest", "suggested", "suggests", "suggestion", "suggestions",
    "improve", "improved", "improves", "improving",
    "optimize", "optimized", "optimizes", "optimizing",
    "investigate", "investigated", "investigates", "investigating",
    "consider", "considered", "considers", "considering",
    "prevent", "prevented", "prevents", "preventing",
]
_BANNED_SUMMARY_WORD_PATTERNS = [
    re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE) for word in _BANNED_SUMMARY_WORDS
]


def _sanitize_summary(text: str) -> str:
    """
    Deterministically strip any advice/recommendation language from the
    factual summary text - defense-in-depth behind _FACTUAL_ONLY_RULE.
    Never applied to rule-engine recommendation text.
    """
    if not text:
        return text
    for pattern in _BANNED_SUMMARY_PHRASES:
        text = pattern.sub("this condition", text)
    for pattern in _BANNED_SUMMARY_WORD_PATTERNS:
        text = pattern.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# TRUNCATION SAFETY NET FOR THE SUMMARY
# Root cause of mid-sentence cutoffs (e.g. "...indicating that the machine"):
# ask_llm() -> _stream_chat() enforces a hard num_predict token cap (see
# llm/llm_handler.py DEFAULT_OPTIONS). The moment Ollama hits that cap it
# simply stops emitting tokens - there is no "wrap up the sentence" step on
# the model side, so a reply that needed a few more tokens than the cap
# just ends wherever generation happened to be, mid-word/mid-number/
# mid-sentence. This is most likely to bite compare-machine and other
# multi-metric replies: decimal percentages like "93.74%" tokenize into
# several small tokens each (far more expensive per fact than plain
# prose), so a 2-4 sentence answer citing several such numbers can run
# the model close to the cap even though 110 tokens sounds generous for a
# few sentences of prose.
# Nothing downstream previously checked the SUMMARY text for this -
# _is_complete_recommendation_line/_parse_recommendation_reply above are
# what protect the LLM-generated recommendation pills (used for every
# function - see generate_response). This runs on
# every summary, regardless of which of the possible causes actually
# produced a cutoff (token cap, an interrupted stream, etc.) - it is a
# generic "never show a partial sentence" guarantee, not a
# token-cap-specific patch, so it stays correct even if the cap or
# client changes later.


def _finalize_complete_summary(text: str) -> str:
    """
    Guarantee `text` always ends on a complete sentence, shortening it
    rather than ever displaying a mid-sentence (or mid-number/mid-machine-
    name) cutoff. Never lengthens or rewords the text - only removes a
    trailing incomplete fragment, or, in the rare case the entire reply
    is one unfinished sentence, closes it off at the last safe clause
    boundary instead of leaving it dangling.
    """
    text = (text or "").strip()
    if not text:
        return text

    sentences = _core()._split_sentences(text)
    if not sentences:
        return text

    if _SENTENCE_END_RE.search(sentences[-1].strip()):
        # Already ends cleanly - nothing to trim.
        return text

    complete_sentences = sentences[:-1]
    if complete_sentences:
        # Drop the trailing, unfinished sentence; everything before it is
        # already a complete, grammatically correct answer on its own.
        return " ".join(s.strip() for s in complete_sentences).strip()

    # The cap was hit before even the FIRST sentence finished - there is
    # no earlier complete sentence to fall back on. Rather than show a
    # bare fragment, back up to the last clause boundary (a comma is
    # almost always right after a complete clause and right before the
    # cut-off continuation) or, failing that, drop trailing dangling
    # connector words (the same list used for recommendation pills) so
    # the sentence never ends mid metric/number/machine-name.
    only = sentences[0].strip()
    last_comma = only.rfind(",")
    if last_comma > len(only) * 0.3:
        only = only[:last_comma].strip()
    else:
        words = only.split()
        while words and re.sub(r"[^A-Za-z]", "", words[-1]).lower() in _DANGLING_LINE_ENDINGS:
            words.pop()
        only = " ".join(words).strip()

    only = only.rstrip(",;: ")
    if only and not _SENTENCE_END_RE.search(only):
        only += "."
    return only


# Recommendations for the manufacturing analytics functions (OEE, availability, performance, quality,
# production, downtime, rejection, comparisons - see generate_response) are generated by the LLM itself, in the
# same single "Response" call as the analysis, directly from the actual returned data (see
# _RECOMMENDATION_SECTION_RULE) - never from a hardcoded per-metric mapping.

# "WHY" QUERIES WITH NO IDENTIFIABLE ROOT CAUSE
# Per product requirement: if the backend recorded downtime but has no
# logged reason for it (an analytical "why"/"reason for"/"cause of"
# query against downtime data that comes back with an empty reason
# breakdown), the reply must be the exact fixed sentence below - never an
# LLM-generated guess at a cause the data doesn't actually contain. This
# is checked deterministically, before any LLM call, off the raw
# (untrimmed) backend result.

_DOWNTIME_FUNCTIONS = {"get_machine_downtime", "get_downtime_analytics"}
_DOWNTIME_REASON_FIELD = {
    "get_machine_downtime": "downtime_by_reason",
    "get_downtime_analytics": "reasons",
}

_ROOT_CAUSE_UNKNOWN_REPLY = (
    "The available data summarizes the recorded results but does not "
    "identify the exact reason or root cause."
)


def _why_query_missing_root_cause(function_name, user_query, data):
    """
    True only when: this is a downtime function, the user's own query is
    an analytical "why"/"reason for"/"cause of" question, and every
    record in the result has no reason/cause breakdown at all (an empty
    reasons list) - i.e. the backend genuinely has nothing to attribute
    the downtime to, not merely a case the LLM summarized briefly.
    """
    if function_name not in _DOWNTIME_FUNCTIONS:
        return False
    if not _WHY_PATTERN.search(user_query or ""):
        return False
    reason_field = _DOWNTIME_REASON_FIELD[function_name]
    records = data if isinstance(data, list) else [data]
    if not records:
        return False
    for record in records:
        if not isinstance(record, dict):
            return False
        if record.get(reason_field):
            return False
    return True
