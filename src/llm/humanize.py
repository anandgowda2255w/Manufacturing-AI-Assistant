"""Turn a verified, deterministic COSMOS answer into a natural conversational reply - without changing any fact.

COSMOS computes every figure itself (answer_builder.py writes the verified answer). This module only asks the language
model to re-say that answer the way a knowledgeable colleague would reply to the exact question, then checks the
result: every number in the reply must already appear in the verified answer, and every machine ID that the verified
answer names must still be there. If the check fails, the model is unavailable, or the reply comes back empty, the
verified answer is returned unchanged. The collapsed "Details and data coverage" part is never sent through the model.

Disable with COSMOS_HUMANIZE_ANSWERS=off.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Callable, Optional

from llm.answer_builder import DETAILS, KEEP

_log = logging.getLogger(__name__)

_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")
_NO_DATA = re.compile(r"\b(?:don[’']?t|do\s+not|doesn[’']?t|does\s+not|can[’']?t|cannot)\s+have\b|"
                      r"\bno\s+(?:\w+\s+)?data\b|\bnot\s+available\b|\bunavailable\b|\bno\s+records?\b", re.I)

PROMPT = """You are a manufacturing operations colleague answering a production manager's question in a chat.

Question: {question}

Verified answer (every number and fact here is correct; nothing else is known):
---
{answer}
---

Rewrite the verified answer as a clear, well-written reply to the question, laid out like this:
1. One opening sentence in **bold** that answers the question directly.
2. One short paragraph (2-4 sentences) with the breakdown, written as flowing sentences that connect the figures,
   most important first. Leave out minor details rather than listing everything.
3. Only if the verified answer has a caveat that changes how the numbers are read, one short final sentence in
   _italics_. Otherwise nothing after the paragraph.
Rules:
- No bullet points, numbered lists, headings, tables or labels like "Answer:".
- Never add a statement that is not in the verified answer - not even a negative one ("no interruptions") - and never
  say what drove, dominated or explains a value unless the verified answer says so. If the verified answer is short,
  keep the reply short.
- Use ONLY facts and numbers from the verified answer. Copy every number, percentage and duration exactly as written
  (keep hh:mm:ss as hh:mm:ss). Do not round, convert, add, infer or estimate anything. Do not add advice, causes,
  judgements or recommendations that are not in the verified answer.
- Copy every name exactly as written in the verified answer, character for character: machine names (with the ID in
  brackets where shown), downtime reasons, alarm codes and descriptions, programs, products, shifts. Never shorten,
  expand, translate or tidy a name (keep "Setting Time(M2)" and "CLOSE A- Machine Cleaning (Maximum 15 Minutes)"
  exactly). Use only plain hyphens.
- Speak about the plant and its machines, never as part of it: "The plant produced ...", "the machine produced ...",
  never "we", "our" or "us".
Reply with the rewritten answer only."""


def enabled() -> bool:
    return os.environ.get("COSMOS_HUMANIZE_ANSWERS", "on").strip().lower() not in ("off", "0", "false", "no")


def _numbers(text: str) -> set:
    return {n.replace(",", "").lstrip("-") for n in _NUMBER.findall(text or "")}


# words that may follow a number without saying what it counts ("246 and 243", "1,515 today")
_FILLER = {"a", "an", "and", "across", "as", "at", "by", "during", "each", "for", "from", "in", "last", "of", "on",
           "or", "over", "per", "than", "that", "the", "then", "this", "to", "today", "was", "were", "while", "with",
           "yesterday"}
# a number may also end a clause on its own ("... with DCMC-1 at 59."): the unit is already clear from the sentence
_CLAUSE_END = re.compile(r"[*_]*\s*(?:[.,;:!?]|$)")
_UNIT_WINDOW = 3


def _word_stem(word: str) -> str:
    w = word.lower()
    return w[:-1] if len(w) > 3 and w.endswith("s") else w


def _number_contexts(text: str) -> dict:
    """number -> what follows each occurrence: "%", the next words, or None when the number stands alone.

    Times (04:02:30) and dates (2026-11-30) are left out: their parts are not quantities with a unit."""
    out = {}
    text = text or ""
    for m in _NUMBER.finditer(text):
        before, after = text[max(0, m.start() - 1):m.start()], text[m.end():]
        if before == ":" or re.match(r"[:\-/]\d", after) or (m.group().startswith("-") and before.isdigit()):
            continue
        rest = after.lstrip("*_ ")
        if rest.startswith("%"):
            ctx = "%"
        elif _CLAUSE_END.match(after):
            ctx = "end"
        else:
            words = re.match(r"((?:[A-Za-z][\w'’-]*\s*){1,%d})" % _UNIT_WINDOW, rest)
            ctx = tuple(_word_stem(w) for w in words.group(1).split()) if words else None
        out.setdefault(m.group().replace(",", "").lstrip("-"), []).append(ctx)
    return out


def _numbers_out_of_context(reply: str, source: str) -> list:
    """Numbers the reply attaches to something other than what the verified answer counts with them.

    "the plant (37 machines)" re-said as "shift C had the largest share of machines (37)" keeps the figure but
    makes a new claim with it. A number that the verified answer always writes with a unit word must be followed by
    one of those words in the reply too; a number the verified answer also uses on its own is not checked."""
    src = _number_contexts(source)
    bad = []
    for number, contexts in _number_contexts(reply).items():
        allowed = src.get(number)
        if not allowed or any(c in (None, "end") or (c != "%" and c[0] in _FILLER) for c in allowed):
            continue
        units = {c if c == "%" else w for c in allowed for w in ((c,) if c == "%" else c)}
        for ctx in contexts:
            if ctx == "end" and "%" not in units:
                continue
            first = ctx if ctx in (None, "%", "end") else ctx[0]
            if first not in units and (first not in _FILLER or units == {"%"}):
                bad.append(number)
                break
    return bad


def verify(reply: str, source: str, machine_ids=None) -> Optional[str]:
    """None when ``reply`` only uses facts of ``source``; otherwise the reason it was rejected."""
    if not reply or not reply.strip():
        return "empty reply"
    if len(reply.strip()) < min(60, 0.3 * len(source.strip())) or not re.search(r"[.!?)\]%*_]\s*$", reply.strip()):
        return "reply looks truncated"
    if _LIST_LINE.search(reply) and not _LIST_LINE.search(source):
        return "reply uses a list layout"
    renamed = _altered_names(reply, source)
    if renamed:
        return "names not copied exactly: " + ", ".join(renamed[:3])
    if _NO_DATA.search(reply) and not _NO_DATA.search(source):
        return "claims missing data that the verified answer has"
    extra = _numbers(reply) - _numbers(source)
    if extra:
        return "numbers not in the verified answer: " + ", ".join(sorted(extra)[:5])
    from llm.claim_guard import unsupported_claims
    claims = unsupported_claims(reply, source)
    if claims:
        return "claims not in the verified answer: " + ", ".join(claims[:5])
    moved = _numbers_out_of_context(reply, source)
    if moved:
        return "numbers used for something else: " + ", ".join(moved[:5])
    ids = _machine_ids() if machine_ids is None else list(machine_ids)
    low_source, low_reply = source.lower(), reply.lower()
    missing = {mid for mid in ids if mid.lower() in low_source and mid.lower() not in low_reply}
    if missing:
        return "machine IDs dropped: " + ", ".join(sorted(missing)[:5])
    # any ID-like token in the reply (one sharing the configured IDs' common start) must appear exactly as in the
    # verified answer - a shortened or altered ID is rejected
    stem = _id_stem(ids)
    if stem:
        altered = [t for t in re.findall(r"\w+", reply) if t.lower().lstrip("_").startswith(stem)
                   and t.lower() not in low_source]
        if altered:
            return "machine ID altered: " + ", ".join(altered[:3])
    return None


_LIST_LINE = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+")
# Recorded labels that carry a code or bracketed qualifier - "Setting Time(M2)", "Others(M999)",
# "CLOSE A- Machine Cleaning (Maximum 15 Minutes)", "STAR-02(SR-32)": the bracket part identifies the label.
_BRACKET = re.compile(r"\([A-Za-z][^()]{0,40}\)")
_DASHES = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "–": "-", "­": ""})


def normalise_dashes(text: str) -> str:
    """Model replies sometimes write names with non-breaking or en dashes ("STAR‑02"); names use plain hyphens."""
    return (text or "").translate(_DASHES)


def _altered_names(reply: str, source: str) -> list:
    """Recorded labels the reply refers to (by their bracket part) without copying the whole label exactly."""
    out = set()
    for m in _BRACKET.finditer(source):
        before = source[:m.start()]
        words = before.split()
        taken = []
        for w in reversed(words[-6:]):
            w = w.strip("*")
            if w and not re.search(r"[%),;:]", w) and (w[0].isupper() or w[0].isdigit() or w.endswith("-")):
                taken.insert(0, w)
            else:
                break
        if not taken:
            continue                                   # "(no power / no signal)" after a lowercase word: not a name
        name = " ".join(taken)
        start = before.rfind(taken[0])
        label = source[start:m.end()]
        if label in reply:
            continue
        tail = " ".join(taken[-2:])
        # the code without the exact name ("Setting(M2)"), or the end of the name without its code ("Machine
        # Cleaning"), where the verified answer always writes the full label
        bare_in_source = re.search(re.escape(name) + r"(?!\s*\()", source) is not None
        if m.group(0) in reply or (len(tail) >= 6 and tail in reply and not bare_in_source):
            out.add(label)
    # configured machine names exactly as DigiFAC has them ("HMC -2", not "HMC-2")
    for name in _machine_names():
        if name in source and name not in reply:
            squeezed = re.sub(r"\s+", "", name)
            if squeezed != name and squeezed in re.sub(r"(?<=\w)\s+(?=-)|(?<=-)\s+(?=\w)", "", reply):
                out.add(name)
    return sorted(out)


def _machine_names() -> list:
    try:
        from llm.machine_resolver import get_resolver
        return [str(m["machine_name"]) for m in get_resolver().all_machines() if m.get("machine_name")]
    except Exception:
        return []


def _machine_ids() -> list:
    """The configured machine IDs (from the machine registry - no ID format is written in code)."""
    try:
        from llm.machine_resolver import get_resolver
        return [str(m["machine_id"]) for m in get_resolver().all_machines() if m.get("machine_id")]
    except Exception:
        return []


def _id_stem(ids) -> str:
    """The start every configured ID shares (e.g. "digifac00001d01m"), at least 4 letters/digits; "" when the
    IDs share none, so ordinary words are never taken for IDs."""
    if len(ids) < 2:
        return ""
    stem = os.path.commonprefix([str(i).lower().lstrip("_") for i in ids])
    return stem if len(re.sub(r"\W", "", stem)) >= 4 else ""


def humanize(answer: str, question: str, ask: Optional[Callable[..., str]] = None) -> str:
    """Conversational version of ``answer`` (or ``answer`` itself when that cannot be done safely)."""
    if not answer or not question or not enabled():
        return answer
    main, sep, details = answer.partition(DETAILS)
    # explanation notes after the KEEP marker are not reworded: they are re-attached exactly as written
    main, keep_sep, keep_text = main.partition(KEEP)
    try:
        if ask is None:
            from llm.llm_handler import ask_llm as ask
        # generous output budget: reasoning models spend part of it before writing the reply
        reply = ask(PROMPT.format(question=question.strip(), answer=main.strip()), label="Humanize answer",
                    options={"num_predict": 1200, "temperature": 0.3})
        reply = normalise_dashes(str(reply or "").strip())
    except Exception:
        _log.warning("humanize: model unavailable; verified answer kept", exc_info=True)
        return answer
    # numbers the reader typed (a date such as "13 May 2026") may be repeated even where the verified answer does
    # not write them
    problem = verify(reply, main + "\n" + question)
    if problem:
        _log.info("humanize: rewrite rejected (%s); verified answer kept", problem)
        return answer
    kept_part = ("\n\n" + keep_text.replace(KEEP, "").strip()) if keep_sep else ""
    return reply + kept_part + ("\n\n" + sep + details if sep else "")
