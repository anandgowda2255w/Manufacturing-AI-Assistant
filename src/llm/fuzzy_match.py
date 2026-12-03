"""
fuzzy_match.py — generic fuzzy entity resolution.

A single, reusable matching engine used to tolerate minor spelling
mistakes, typos, and case differences when a user's raw text is
compared against a *known vocabulary* of entities (machine names/
aliases/IDs, supported metrics, supported analysis types, supported
recommendation types, ...).

This module contains NO entity-specific knowledge and NO individual
"typo -> correction" pairs. It only knows how to score how close two
strings are (difflib's SequenceMatcher ratio, which is a good,
dependency-free approximation of edit-distance similarity) and how to
turn a set of scored candidates into one of three outcomes:

  * a single high-confidence match          -> resolve automatically
  * several equally-good matches            -> ambiguous, ask the user
  * nothing close enough                    -> no match

Callers (llm/machine_resolver.py, llm/entity_vocabulary.py and the
modules that use it) supply the vocabulary - built from whatever
metadata/constants already exist in the app (DB machine rows, alias
tables, SCOPE_ANALYSIS_TYPES, supported-metric keyword lists, ...) - so
this stays generic and scales to new machines/metrics/analysis types/
recommendation types with zero changes here.
"""

from __future__ import annotations

import difflib
import re

# Below this similarity score a candidate is not considered a match at
# all. Tuned to catch common single/double-character typos and
# transpositions ("hydrulic" vs "hydraulic", "perfomance" vs
# "performance") without matching unrelated short words to each other.
DEFAULT_THRESHOLD = 0.74

# Very short tokens (<=2 chars) are excluded from fuzzy scoring - at
# that length almost anything scores "close" to almost anything else,
# so fuzzy matching them produces false positives rather than catching
# real typos. Short tokens are still matched via exact/alias lookup
# elsewhere (e.g. "m1", "oee" survive because "oee" is 3 chars and
# already handled as an exact vocabulary entry before fuzzy scoring
# ever runs).
MIN_FUZZY_TOKEN_LEN = 3


# words that join or frame the parts of a question; never merged with a neighbour into a two-word term
_JOINING_WORDS = frozenset("and or also plus then of for the a an to with in on at by from is are was were what "
                           "show me give tell its their it this that same vs versus compare".split())


def _norm(s: str) -> str:
    return (s or "").strip().lower()


def similarity(a: str, b: str) -> float:
    """Similarity ratio in [0, 1] between two strings (case-insensitive)."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def best_matches(token: str, vocabulary, threshold: float = DEFAULT_THRESHOLD):
    """
    Score `token` against every string in `vocabulary` (an iterable of
    strings). Returns a list of (candidate, score) pairs with
    score >= threshold, sorted by score descending (exact matches
    first).
    """
    token = _norm(token)
    if not token:
        return []
    scored = []
    for candidate in vocabulary:
        score = similarity(token, candidate)
        if score >= threshold:
            scored.append((candidate, score))
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored


def fuzzy_resolve_entity(raw: str, canonical_map: dict, threshold: float = DEFAULT_THRESHOLD):
    """
    Resolve a raw, possibly-misspelled string to one canonical entity
    name.

    canonical_map: {canonical_name: {variant_1, variant_2, ...}} where
    the variants are every already-known alias/abbreviation/synonym for
    that entity (the canonical name itself does not need to be
    repeated in its own variant set).

    Returns:
      (canonical_name, [])            - unique, high-confidence match
      (None, [canonical_name, ...])   - multiple equally-close matches;
                                         caller should ask the user to
                                         pick one instead of guessing
      (None, [])                      - no reasonable match
    """
    raw_norm = _norm(raw)
    if not raw_norm:
        return None, []

    # 1. Exact match (canonical name or a declared variant) always wins,
    #    regardless of length - this is not fuzzy matching.
    for canonical, variants in canonical_map.items():
        if raw_norm == _norm(canonical) or raw_norm in {_norm(v) for v in variants}:
            return canonical, []

    if len(raw_norm) < MIN_FUZZY_TOKEN_LEN:
        return None, []

    variant_to_canonicals: dict[str, set] = {}
    for canonical, variants in canonical_map.items():
        for v in {canonical, *variants}:
            variant_to_canonicals.setdefault(_norm(v), set()).add(canonical)

    matches = best_matches(raw_norm, variant_to_canonicals.keys(), threshold=threshold)
    if not matches:
        return None, []

    top_score = matches[0][1]
    top_canonicals: set = set()
    for variant, score in matches:
        if score >= top_score - 1e-9:
            top_canonicals |= variant_to_canonicals[variant]

    if len(top_canonicals) == 1:
        return next(iter(top_canonicals)), []
    return None, sorted(top_canonicals)


_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']*")


def fuzzy_correct_text(text: str, canonical_map: dict, threshold: float = DEFAULT_THRESHOLD,
                       keep_words=()) -> str:
    """
    Best-effort typo normalization for free text (e.g. a whole user
    query) against a term vocabulary such as supported metrics/analysis
    names/recommendation types: any word or two-word phrase in `text`
    that is not already an exact vocabulary term, but is a unique
    high-confidence fuzzy match for exactly one canonical term, is
    rewritten to that canonical term's own spelling - so downstream
    literal/regex checks written against the canonical spelling
    (`\\bdowntime\\b`, `\\boee\\b`, ...) keep working unmodified.

    Two-word canonical phrases (e.g. "preventive measures") are checked
    first against consecutive word pairs; single-word canonical terms
    are then checked against any remaining words. A word/phrase with
    more than one equally-close canonical match is left untouched
    (never guesses).

    This never changes machine IDs/names, dates, or anything else not
    present in `canonical_map` - it is purely a vocabulary-driven
    rewrite. Words in `keep_words` are real words of their own and are never
    rewritten, even when they look close to a vocabulary term.
    """
    if not text:
        return text

    exact_terms = set()
    two_word_canonicals = []
    for canonical, variants in canonical_map.items():
        for term in {canonical, *variants}:
            exact_terms.add(_norm(term))
            if " " in term:
                two_word_canonicals.append(canonical)

    keep = {_norm(w) for w in keep_words}
    tokens = list(_WORD_RE.finditer(text))
    if not tokens:
        return text

    replacements = {}  # (start, end) -> replacement text

    # --- two-word phrases first (e.g. "preventve measures" -> "preventive measures") ---
    for i in range(len(tokens) - 1):
        w1, w2 = tokens[i], tokens[i + 1]
        # only treat as a candidate pair if they're adjacent words
        # (allow a single space between them, same as natural typing)
        if text[w1.end():w2.start()] != " ":
            continue
        pair = f"{w1.group(0)} {w2.group(0)}"
        if _norm(pair) in exact_terms:
            continue
        # a pair holding a word that is already a correct vocabulary term is not a misspelt phrase: "in alarm"
        # would otherwise score close to the variant "alarm" and become "alarm history"
        if _norm(w1.group(0)) in exact_terms or _norm(w2.group(0)) in exact_terms:
            continue
        if _norm(w1.group(0)) in keep or _norm(w2.group(0)) in keep:
            continue
        # a joining word is never half of a misspelt term: "and setuptime" became "setup time", which swallowed the
        # "and" that splits "production of HMC-2 last month and setuptime of VC-9 yesterday" into two parts
        if _norm(w1.group(0)) in _JOINING_WORDS or _norm(w2.group(0)) in _JOINING_WORDS:
            continue
        canonical, candidates = fuzzy_resolve_entity(pair, canonical_map, threshold=threshold)
        if canonical and canonical in two_word_canonicals:
            replacements[(w1.start(), w2.end())] = canonical

    # --- single words (skip any already covered by a phrase match above) ---
    covered = set()
    for (start, end) in replacements:
        covered.add((start, end))

    def _within_covered(pos):
        return any(s <= pos < e for (s, e) in covered)

    for m in tokens:
        if _within_covered(m.start()):
            continue
        word = m.group(0)
        if _norm(word) in exact_terms or _norm(word) in keep:
            continue
        if len(word) < MIN_FUZZY_TOKEN_LEN:
            continue
        canonical, candidates = fuzzy_resolve_entity(word, canonical_map, threshold=threshold)
        if canonical:
            replacements[(m.start(), m.end())] = canonical

    if not replacements:
        return text

    out = []
    last = 0
    for (start, end) in sorted(replacements):
        if start < last:
            continue  # overlapping span already consumed by a phrase match
        out.append(text[last:start])
        out.append(replacements[(start, end)])
        last = end
    out.append(text[last:])
    return "".join(out)
