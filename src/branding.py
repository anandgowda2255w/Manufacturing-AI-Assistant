"""What users see the product and its data system called - the single place to change it.

* ``product_name()``  - shown on every screen, page title and PDF/Excel export.
                        Setting: MFGAI_PRODUCT_NAME (default "Manufacturing AI Assistant").
* ``source_system()`` - how answers refer to the system the machine data is recorded in ("the system counted
                        722 parts"). Setting: MFGAI_SOURCE_SYSTEM_NAME (default "the system").
* ``neutral(text)``   - user-facing text with the underlying system's brand replaced by that neutral wording. Applied
                        to every chatbot answer, clarification and error message and to the exports. Machine IDs
                        (e.g. ``_FACTORY00001D01M07``), settings names (``MFGAI_...``) and database/table names are
                        never changed - only whole words that name the product or the data system.
"""
from __future__ import annotations

import os
import re
from typing import Any

from dotenv import load_dotenv

load_dotenv()

DEFAULT_PRODUCT_NAME = "Manufacturing AI Assistant"
DEFAULT_SOURCE_SYSTEM = "the system"

# the data system's brand as a whole word - never part of an ID ("_FACTORY001...") or a setting ("MFGAI_DATA_...")
_SYSTEM = r"(?<![\w-])factory\s?db(?![\w-])"
_PRODUCT = re.compile(r"(?<![\w-])mfgai(?![\w-])", re.I)
_VERBS = (r"counted|counts|recorded|records|reports?|reported|calculates?|calculated|shows?|showed|has|had|uses?|"
          r"used|keeps?|kept|expects?|expected|produces?|produced|does|did|stores?|stored|writes?|wrote|marks?|"
          r"marked|treats?|treated|includes?|included|defines?|defined|applies|applied|evaluates?|evaluated|"
          r"counts?|takes?|took|samples?|sampled|is|was|are|were|would|will|can|cannot|could")
_VERB_SET = set(_VERBS.replace("?", "").split("|")) | {"behaves", "behave", "gives", "sends", "provides", "logs",
                                                        "itself", "does"}
_OWNED = {"behaviour", "behavior", "rule", "rules", "logic", "definition"}
_PLAIN_NOUNS = {"users", "machines", "records", "settings", "tables", "views", "ids", "fields", "codes", "values",
                "windows", "screens", "accounts", "flags", "types"}


def product_name() -> str:
    return os.environ.get("MFGAI_PRODUCT_NAME", "").strip() or DEFAULT_PRODUCT_NAME


def source_system() -> str:
    return os.environ.get("MFGAI_SOURCE_SYSTEM_NAME", "").strip() or DEFAULT_SOURCE_SYSTEM


def _capitalised(text: str) -> str:
    return text[:1].upper() + text[1:]


_ADVERBS = {"also", "still", "only", "then", "now", "always", "never", "already", "itself", "too"}


def neutral(text: Any) -> Any:
    """``text`` with the data system's and the product's internal names replaced for users (non-strings unchanged).

    "FactoryDB counted 722 parts" -> "The system counted 722 parts"; "FactoryDB's Program Mapping Sheet" -> "the
    system's Program Mapping Sheet"; "FactoryDB alarm records" -> "alarm records"; "recorded by FactoryDB" -> "recorded
    by the system"; "MFGAI" -> the product name."""
    if not isinstance(text, str) or not text:
        return text
    system = source_system()
    out = text
    out = re.sub(r"(?<![\w-])factory\s?db-(?=[a-z])", "", out, flags=re.I)                    # "FactoryDB-recorded"
    out = re.sub(_SYSTEM + r"['’]s\b", system + "'s", out, flags=re.I)                    # possessive

    def before_word(match):
        lead, word = match.group(1) or "", match.group(2)
        low = word.lower()
        if low in _OWNED:
            return f"{lead}{system}'s {word}"                          # "FactoryDB behaviour" -> "the system's behaviour"
        if low in _PLAIN_NOUNS:
            return f"{lead}{word}"                                      # "FactoryDB users" -> "users"
        # an adverb before the verb ("FactoryDB also reports", "FactoryDB still shows") keeps the subject too
        verb = (low in _VERB_SET or low in _ADVERBS
                or (word.islower() and re.search(r"(?:[^s]s|ed)$", word)))
        if verb or (lead and word[:1].isupper()):
            return f"{lead}{system} {word}"            # "FactoryDB counted", "by FactoryDB Setting" -> "by the system Setting"
        return f"{lead}{word}"                                          # "FactoryDB alarm records" -> "alarm records"
    out = re.sub(r"(\b(?:by|from|in|of|per|via|to|into)\s+)?" + _SYSTEM + r"\s+([A-Za-z][\w/-]*)", before_word, out,
                 flags=re.I)
    out = re.sub(_SYSTEM, system, out, flags=re.I)                     # anything else ("in FactoryDB (", "FactoryDB.")
    out = _PRODUCT.sub(product_name(), out)
    # a sentence (or line, list item, bold text) that now starts with the neutral wording is capitalised
    out = re.sub(rf"(^\s*(?:[-*•]\s+)?|[.!?]\s+|\n\s*(?:[-*•]\s+|\d+\.\s+)?|\*\*|\(){re.escape(system)}",
                 lambda m: m.group(1) + (_capitalised(system) if m.group(1) != "(" else system), out)
    out = re.sub(r"\bthe the\b", "the", out, flags=re.I)
    return out


def neutral_deep(value: Any, *, skip_keys=("machine_id", "machine_ids", "dashboard_row")) -> Any:
    """``neutral`` applied to every string inside a response (dicts, lists), leaving machine IDs untouched."""
    if isinstance(value, str):
        return neutral(value)
    if isinstance(value, dict):
        return {k: (v if k in skip_keys else neutral_deep(v, skip_keys=skip_keys)) for k, v in value.items()}
    if isinstance(value, list):
        return [neutral_deep(v, skip_keys=skip_keys) for v in value]
    if isinstance(value, tuple):
        return tuple(neutral_deep(v, skip_keys=skip_keys) for v in value)
    return value
