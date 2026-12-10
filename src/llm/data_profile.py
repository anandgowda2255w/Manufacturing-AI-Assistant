"""What the chatbot knows about its own data, built at runtime (never written into a reply).

Questions about the data or the assistant itself ("Is this live or simulated data?", "What period do you have?",
"How many machines are there?", "Can I upload a file?") are answered by the model from these facts only, so the
answer always matches the deployment: the data-source setting (the same one that drives the on-screen banner), the
recorded date range, the machines the asking user may see, and the analyses the registered functions provide.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from typing import Callable, Optional

_CACHE_SECONDS = 30.0
_cache: dict = {}

# A question about the data or the assistant itself, not an analysis. Plain analysis wording ("which machines are in
# alarm") does not match: only words about where the data comes from, how current it is, what it covers or uploads.
_DATA_QUESTION = re.compile(
    r"\b(simulat\w*|dummy\s+data|fake\s+data|test\s+data|live\s+(?:machine\s+)?data|real(?:-time)?\s+(?:machine\s+)?data"
    r"|real\s+machines?|data\s+source|source\s+of\s+(?:the\s+|this\s+|your\s+)?data"
    r"|where\s+(?:does|do|is)\s+(?:the\s+|this\s+|your\s+)?data|upload\w*"
    r"|(?:what|which)\s+(?:period|dates?|date\s+range|time\s+range)\s+(?:of\s+data\s+)?(?:do\s+you|does\s+(?:the|this)\s+data)"
    r"|how\s+(?:up\s+to\s+date|recent|current|old|fresh)\s+is\s+(?:the|this|your)\s+data"
    r"|what\s+data\s+(?:do\s+you|does\s+(?:it|this))\s+(?:have|use|cover)"
    r"|how\s+many\s+machines\s+(?:do\s+you|are\s+there|does\s+the\s+plant|in\s+(?:the|this)\s+plant)"
    r"|(?:list|which|what)\s+(?:all\s+)?(?:the\s+)?machines\s+(?:do\s+you\s+(?:have|know|cover)|are\s+configured))\b",
    re.I)


def is_data_question(text: str) -> bool:
    return bool(_DATA_QUESTION.search(text or ""))


def _date(iso) -> str:
    import datetime
    try:
        return datetime.date.fromisoformat(str(iso)[:10]).strftime("%d-%b-%Y")
    except (TypeError, ValueError):
        return str(iso) if iso else "unknown"


def build_profile(user_id=None, *, authorized: Optional[Callable] = None) -> dict:
    """Facts about this deployment's data, for the asking user (machines limited to what that user may access)."""
    key = ("profile", user_id)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    from analytics.analytics_engine import get_db_date_range
    from dashboard.data_source import is_simulated
    from llm.function_schemas import FUNCTION_SCHEMAS
    from llm.machine_resolver import get_resolver

    machines = get_resolver().all_machines()
    if user_id is not None and authorized is not None:
        machines = [m for m in machines if authorized(user_id, m["machine_id"])]
    families = Counter(re.match(r"[A-Za-z]+", m["machine_name"]).group(0).upper()
                       for m in machines if re.match(r"[A-Za-z]+", m["machine_name"] or ""))
    try:
        rng = dict(get_db_date_range())
    except Exception:
        rng = {}
    analyses = sorted({s.get("short_description", "").split(";")[0].strip() for s in FUNCTION_SCHEMAS
                       if s.get("short_description")})
    profile = {
        "simulated": is_simulated(),
        "source": ("the FactoryDB machine simulator (simulated values, not real machines)" if is_simulated()
                   else "real FactoryDB plant data recorded from the machines"),
        "storage": "the FactoryDB database (read-only)",
        "first_date": _date(rng.get("min_date")),
        "last_date": _date(rng.get("max_date")),
        "machine_count": len(machines),
        "machine_names": [m["machine_name"] for m in machines],
        "families": {k: v for k, v in families.items() if v >= 2},
        "analyses": analyses,
        "uploads": False,
        "languages": "English only",
        "forecasts": False,
    }
    _cache[key] = (time.monotonic(), profile)
    return profile


def profile_text(profile: dict) -> str:
    """The facts as prompt text."""
    families = ", ".join(f"{k} ({v})" for k, v in sorted(profile["families"].items())) or "none"
    return "\n".join([
        f"- Data source: {profile['source']}.",
        f"- Read from: {profile['storage']}.",
        f"- Recorded data available from {profile['first_date']} to {profile['last_date']}.",
        f"- Machines this user can see: {profile['machine_count']} ({', '.join(profile['machine_names'])}).",
        f"- Machine families (names starting with the same letters): {families}.",
        "- Analyses available: " + "; ".join(profile["analyses"]) + ".",
        "- Uploading files or data: not supported - all data comes from the FactoryDB database.",
        "- Forecasts or predictions: not supported - only recorded data is reported.",
        f"- Languages: {profile['languages']}.",
    ])
