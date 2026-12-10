"""
entity_vocabulary.py — canonical vocabulary for the entity families
that get fuzzy-matched via llm/fuzzy_match.py: supported metrics,
supported analysis types, and supported recommendation/advice types.

This is deliberately NOT a "typo -> correction" table. Every key below
is a term the codebase already checks for literally (see the regex
patterns in llm/ambiguity.py, llm/function_selector.py, and
llm/assistant.py referenced in each section's comment) - this module
only groups each of those canonical terms together with the synonyms
already used elsewhere for the same concept, so a fuzzy match can be
scored against "everything this concept is already known by" at once.
Adding a new metric/analysis/recommendation type to those existing
single sources of truth (constants.SCOPE_ANALYSIS_TYPES,
llm/function_schemas.py, ...) is enough for it to show up here too -
nothing needs to be duplicated by hand beyond pointing at those same
names.

Machine name/alias/ID vocabulary is intentionally NOT here - it is
already generic and DB-driven in llm/machine_resolver.py, which builds
its own alias table straight from the `machines` table plus the small
static shorthand table already present there.
"""

from constants import SCOPE_ANALYSIS_TYPES

# Canonical metric vocabulary. Matches the literal terms already
# checked via regex in llm/function_selector.py's
# _SINGLE_METRIC_PATTERNS (the purely cosmetic OEE sub-metric display
# hint - see detect_requested_oee_metric's docstring there) and
# llm/ambiguity.py's AMBIGUOUS_PATTERNS - the canonical key here is
# exactly the word those regexes look for, so correcting a typo'd token
# to the canonical key makes the existing regex match succeed
# unmodified.
METRIC_VOCABULARY = {
    "oee":          {"oee", "overall equipment effectiveness"},
    "availability": {"availability"},
    "performance":  {"performance"},
    "quality":      {"quality"},
    "downtime":     {"downtime"},
    "rejection":    {"rejection", "reject", "scrap", "defect"},
    "production":   {"production", "output"},
    "maintenance":  {"maintenance"},
}

# Analysis/scope vocabulary - "comparison" and "recommendation" are
# checked literally in llm/ambiguity.py's UNAMBIGUOUS_PATTERNS; the
# rest are the SCOPE_ANALYSIS_TYPES labels themselves (single source of
# truth already used for the machine-wise/plant-wide clarification UI).
ANALYSIS_VOCABULARY = {
    "comparison":     {"comparison", "compare"},
    "recommendation": {"recommendation", "recommendations", "recommend"},
}
for _selection_type, _entry in SCOPE_ANALYSIS_TYPES.items():
    _label = _entry["label"].lower()
    ANALYSIS_VOCABULARY.setdefault(_label, set()).add(_selection_type)

# Recommendation/advice-request vocabulary - matches the literal terms
# checked via regex in llm/assistant.py's _ACTION_ADVICE_PATTERN
# ("preventive measures", "suggestions", "advice", "tips").
RECOMMENDATION_TYPE_VOCABULARY = {
    "preventive measures": {"preventive measures", "preventive maintenance", "preventive"},
    "suggestions":         {"suggestions", "suggestion"},
    "advice":              {"advice"},
    "tips":                {"tips", "tip"},
}

# Combined vocabulary covering every non-machine entity family this
# skill's fuzzy correction runs against. Kept as one dict so a single
# pass of fuzzy_correct_text() can normalize a whole query in one go
# instead of running the pass once per family.
QUERY_TERM_VOCABULARY = {
    **METRIC_VOCABULARY,
    **ANALYSIS_VOCABULARY,
    **RECOMMENDATION_TYPE_VOCABULARY,
}


# Real words that look close to a vocabulary term but mean something else: "product" (part-wise OEE by product,
# product id) must not become "production".
KEEP_WORDS = {"product", "products", "productwise"}
# Ordinary English words are never "corrected" to a vocabulary term: "this" scored 0.75 against "tips" (a
# recommendation term), so "OEE of HMC-2 this month" became "... tips month", lost its period and asked for one
# (23 Nov 2026; every "this week / this month / is this ..." question). Function words, period words and common
# question words; "set" stays correctable on purpose ("set up time" -> setup time).
COMMON_WORDS = {
    "a", "about", "after", "again", "all", "also", "an", "and", "any", "are", "as", "at", "be", "been", "before",
    "both", "but", "by", "can", "could", "day", "days", "did", "do", "does", "done", "down", "during", "each", "else",
    "every", "few", "first", "for", "from", "get", "give", "go", "good", "got", "had", "has", "have", "here", "how",
    "if", "in", "into", "is", "it", "its", "just", "last", "least", "less", "like", "list", "long", "made", "make",
    "many", "may", "me", "more", "most", "much", "must", "my", "near", "need", "new", "next", "no", "not", "now", "of",
    "off", "on", "once", "one", "only", "or", "other", "our", "out", "over", "past", "per", "please", "same", "see",
    "show", "since", "so", "some", "such", "tell", "than", "that", "the", "their", "them", "then", "there", "these",
    "they", "this", "those", "thus", "till", "to", "today", "too", "two", "under", "until", "us", "very", "want",
    "was", "way", "we", "week", "weeks", "well", "were", "what", "when", "where", "which", "while", "who", "why",
    "will", "with", "within", "would", "year", "years", "yes", "yet", "you", "your", "month", "months", "hour",
    "hours", "date", "dates", "period", "thing", "things", "think", "thin",
}
# a word that is part of a vocabulary term ("time" in "setup time", "tip") is not protected: "setp time" must still
# become "setup time" as one phrase ("up" is left out for the same reason: "set up time")
_PROTECTED = KEEP_WORDS | (COMMON_WORDS - {w for c, vs in QUERY_TERM_VOCABULARY.items() for t in {c, *vs}
                                           for w in t.lower().split()})


def correct_query_terms(user_query: str) -> str:
    """
    Best-effort typo normalization of `user_query` against
    QUERY_TERM_VOCABULARY - see fuzzy_match.fuzzy_correct_text() for
    the matching/ambiguity rules. Safe to call on any query; text with
    nothing to correct is returned unchanged.
    """
    from llm.fuzzy_match import fuzzy_correct_text

    if not user_query:
        return user_query
    return fuzzy_correct_text(user_query, QUERY_TERM_VOCABULARY, keep_words=_PROTECTED)
