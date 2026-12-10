"""Detect claims in model-written text that the source data does not support.

The number checks (humanize.verify, assistant._ungrounded_reply_numbers) stop invented figures, but not invented
explanations: a reply such as "the rate is higher than the typical target for this line ... a potential issue with
tooling wear" passes them because it adds no number. MFGAI data never contains targets, benchmarks or causes unless
FactoryDB recorded them (a downtime reason, an alarm description, a maintenance signal), so a reply that uses such
wording when the source does not is treated as unsupported and the verified answer is used instead.

A word is allowed whenever it already appears in the source (e.g. "standard cycle time" in an OEE limitation, a
recorded reason such as "Tool change", "could not be established" in a coverage note).
"""
from __future__ import annotations

import re
from typing import List

# causes, speculation, comparisons with unstated references, and value judgements
_CLAIM_WORDS = re.compile(
    r"\b(because|due\s+to|caus\w*|reasons?\s+(?:for|behind)|root\s+cause|driven|dominat\w*|stem\w*\s+from|"
    r"interruption\w*|no\s+(?:additional|other|further)\s+\w+|"
    r"likely|unlikely|probabl\w*|possibl\w*|perhaps|presumabl\w*|(?<!\d\s)may(?!\s+\d)|might|could|"
    r"potential\w*|suggest\w*|"
    r"indicat\w*|impl(?:y|ies|ied)|point\w*\s+to|sign\s+of|"
    r"typical\w*|usual\w*|normal\w*|expected|target\w*|benchmark\w*|industry|world[- ]class|goal\w*|"
    r"acceptable|unacceptable|elevated|excessive|concern\w*|worr\w*|alarming|excellent|poor\w*|healthy|unhealthy|"
    r"good\s+news|bad\s+news|wear|worn|tooling|fatigue|operator\s+error|material\s+(?:defect|quality)\w*|"
    r"calibrat\w*|misalign\w*|lubricat\w*|overheat\w*|vibration\w*|process\s+(?:consistency|instability|drift)|"
    r"quality\s+standards?|"
    # maintenance advice: MFGAI offers no maintenance analysis (llm/assistant.py "maintenance_not_available"), so a
    # recommendation such as "focus maintenance on VC-9" is unsupported unless FactoryDB recorded the word
    r"maintenance|maintain\w*|servic(?:e|ed|ing)|repair\w*|overhaul\w*)\b",
    re.I)


# Answers speak about the plant and its machines, never as part of it ("We produced 1,515 parts today", 24 Nov 2026):
# first-person plural is rejected whatever the sources say - a question asking "how did we do" still gets "the plant".
_FIRST_PERSON_PLURAL = re.compile(
    r"\b(?:we|we['’](?:re|ve|ll|d)|our|ours|ourselves|us|let['’]s)\b", re.I)


def first_person_plural(text: str) -> List[str]:
    """"we" / "our" / "us" ... in ``text``, lower-cased, each once."""
    found = []
    for match in _FIRST_PERSON_PLURAL.finditer(text or ""):
        word = match.group(0).lower().replace("’", "'")
        if word not in found:
            found.append(word)
    return found


def unsupported_claims(text: str, *sources: str) -> List[str]:
    """Claim words in ``text`` that none of ``sources`` contains (case-insensitive, whole phrase), and any
    first-person plural ("we", "our", "us"), which answers never use."""
    if not text:
        return []
    source = " ".join(s or "" for s in sources).lower()
    found = first_person_plural(text)
    for match in _CLAIM_WORDS.finditer(text):
        phrase = " ".join(match.group(0).lower().split())
        if not re.search(r"\b" + re.escape(phrase).replace(r"\ ", r"\s+") + r"\b", source) and phrase not in found:
            found.append(phrase)
    return found
