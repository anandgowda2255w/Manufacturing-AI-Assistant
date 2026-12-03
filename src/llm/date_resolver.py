"""
date_resolver.py — Central natural-language date resolution for manufacturing analytics.

Relative periods use the caller's application reference date (normally the
DigiFAC database clock in the configured plant timezone). Month names without
a year retain COSMOS's dataset-year behavior for historical month selection.

Supported expressions include named/ISO/numeric dates, relative dates and
calendar ranges, and complete-dataset phrases. Ambiguous numeric dates require
COSMOS_DATE_FORMAT=DMY|MDY or clarification; they are never guessed.
"""

import re
import datetime
import calendar
import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Month name → number
MONTH_NAMES: dict[str, int] = {
    "january": 1,  "jan": 1,
    "february": 2, "feb": 2,
    "march": 3,    "mar": 3,
    "april": 4,    "apr": 4,
    "may": 5,
    "june": 6,     "jun": 6,
    "july": 7,     "jul": 7,
    "august": 8,   "aug": 8,
    "september": 9,"sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11,"nov": 11,
    "december": 12,"dec": 12,
}

# "entire data", "all records" name a PERIOD only when they are not about a subject: "give me the entire data of
# machines ... in alarm" (23 Nov 2026) asks for all the alarm data of the machines, not for 2023-2026, and ran over
# the whole history (182 s) instead of asking for the period. The generic data/records phrases below therefore do
# not match when followed by of/for/about/on/from + anything but a time word ("entire data of the database" still
# does). Possessive (?:\s*set)?+ so "data set of machines" cannot backtrack to "data" + " set of ...".
_NOT_ABOUT_A_SUBJECT = (r"(?!\s+(?:of|for|about|on|from)\s+(?!(?:the\s+|all\s+)?(?:history|historical|database|dataset|"
                        r"data\s*set|records?|time|recording|period|range)\b))")
_GENERIC_DATA = r"data(?:\s*set)?+\b" + _NOT_ABOUT_A_SUBJECT
_GENERIC_RECORDS = r"records\b" + _NOT_ABOUT_A_SUBJECT
ALL_DATA_PATTERN = r"\ball\s+(?:available\s+)?" + _GENERIC_DATA       # also used by the assistant's range shortcut

COMPLETE_DATASET_PATTERNS = [
    r"\bcomplete\s+(?:production\s+)?history\b",
    r"\bentire\s+(?:production\s+)?history\b",
    r"\ball\s+(?:recorded|available)\s+history\b",
    r"\ball\s+recorded\s+data\b",
    r"\btotal\s+(?:production\s+)?history\b",
    r"\bsince\s+(?:the\s+)?records?\s+(?:first\s+)?began\b",
    r"\blifetime\b",
    r"\bfull\s+(?:production\s+)?history\b",
    r"\blifetime\s+(?:total|production|history|output|downtime|oee|rejection)\b",
    r"\boverall\b",
    r"\ball\s+recorded\s+production\b",
    r"\ball\s+available\s+(?:data|records?)\b",
    r"\bcomplete\s+available\s+(?:data\s+)?dataset\b",
    r"\bentire\s+available\s+(?:data\s+)?dataset\b",
    r"\bcomplete\s+(date\s+)?range\b",
    r"\bentire\s+(date\s+)?range\b",
    ALL_DATA_PATTERN,
    r"\bfull\s+(database|range)\b",
    r"\bfull\s+" + _GENERIC_DATA,
    r"\bcomplete\s+database\b",
    r"\bcomplete\s+" + _GENERIC_DATA,
    r"\bentire\s+dataset\b",
    r"\bwhole\s+dataset\b",
    r"\bfull\s+dataset\b",
    r"\bentire\s+" + _GENERIC_DATA,
    r"\bwhole\s+" + _GENERIC_DATA,
    r"\bentire\s+database\b",
    r"\bwhole\s+database\b",
    r"\bentire\s+history\b",
    r"\bcomplete\s+history\b",
    r"\ball\s+(?:available\s+)?" + _GENERIC_RECORDS,
    r"\bcomplete\s+dataset\b",
    r"\ball\s+dates?\b",
    r"\b__complete_range__\b",
    # General form: "complete/entire/whole/full [available/recorded/historical] history/dataset/data/records/period"
    r"\b(?:complete|entire|whole|full)\s+(?:available\s+|recorded\s+|historical\s+)+"
    r"(?:history|dataset|data\s*set|data|records?|period|range)\b",
    r"\ball\s+(?:the\s+)?(?:available\s+|recorded\s+)?(?:history|historical\s+data)\b",
    r"\b(?:of|for|in|over|across)\s+all\s+time\b",
    r"\bsince\s+(?:the\s+)?(?:beginning|start)\s+of\s+(?:records?|recording|history|data)\b",
]

CUSTOM_RANGE_PATTERNS = [
    r"\bcustom\s+(?:date\s+)?range\b",
    r"\b(?:select|choose|pick)\s+(?:a\s+)?custom\s+(?:date\s+)?range\b",
    r"\b(?:select|choose|pick)\s+(?:my\s+)?dates?\b",
    r"\bmanual(?:ly)?\s+(?:selected\s+)?date\s+range\b",
]


def requests_custom_range(text: str) -> bool:
    """Whether the user explicitly asked to supply a custom period."""
    value = str(text or "").casefold()
    return any(re.search(pattern, value) for pattern in CUSTOM_RANGE_PATTERNS)


def _dataset_year(db_min: str) -> int:
    """Extract the year from the dataset start date string (YYYY-MM-DD)."""
    return int(db_min[:4])


def _last_day(year: int, month: int) -> datetime.date:
    """Return the last calendar day of the given year/month."""
    return datetime.date(year, month, calendar.monthrange(year, month)[1])


def detect_invalid_date_strings(text: str) -> str | None:
    """
    Scan text for date-like tokens that LOOK like dates but are invalid
    (impossible calendar values, wrong format, etc.).

    Returns an error message string if any invalid date-like token is found,
    or None if everything looks fine.

    This must be called BEFORE resolve_dates / _extract_explicit_dates so that
    bad input is rejected immediately rather than silently ignored.
    """
    # Patterns that LOOK like dates:
    #   YYYY-MM-DD  or  YYYY/MM/DD
    #   DD-MM-YYYY  or  DD/MM/YYYY  or  D/M/YYYY
    #   Also catches obvious garbage like 32-13-2026 or abc-xyz

    candidate_patterns = [
        # ISO-ish: four-digit year first
        (r'\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b', 'ymd'),
        # Day-first: four-digit year last
        (r'\b(\d{1,2})[-/](\d{1,2})[-/](\d{4})\b', 'dmy'),
    ]

    errors = []
    for pattern, order in candidate_patterns:
        for m in re.finditer(pattern, text):
            raw = m.group(0)
            try:
                if order == 'ymd':
                    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                else:  # dmy
                    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))

                # Attempt to construct the date — this raises ValueError for
                # impossible calendar dates (Feb 30, month 13, day 32, etc.)
                datetime.date(y, mo, d)

            except (ValueError, OverflowError):
                errors.append(raw)

    if errors:
        bad = ", ".join(f'"{e}"' for e in errors)
        return (
            f"Invalid date: {bad}.\n\n"
            "Please enter a valid date in the format YYYY-MM-DD or select a "
            "valid date range."
        )

    return None


def _extract_explicit_dates(text: str) -> list[str]:
    """Extract and normalise all explicit dates in text → YYYY-MM-DD list."""
    results = []

    def add_date(year, month, day):
        try:
            value = str(datetime.date(int(year), int(month), int(day)))
        except ValueError:
            return
        if value not in results:
            results.append(value)

    # YYYY-MM-DD or YYYY/MM/DD
    for m in re.finditer(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        add_date(y, mo, d)

    # DD/MM/YYYY or D/M/YYYY or DD-MM-YYYY
    for m in re.finditer(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})\b", text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        add_date(y, mo, d)

    month_pattern = "|".join(MONTH_NAMES.keys())

    # April 5 2026 / April 5, 2026
    for m in re.finditer(
        rf"\b({month_pattern})\s+(\d{{1,2}})(?:st|nd|rd|th)?[,]?\s+(\d{{4}})\b",
        text,
        re.IGNORECASE,
    ):
        mo = MONTH_NAMES[m.group(1).lower()]
        add_date(m.group(3), mo, m.group(2))

    # 5 April 2026 / 5th April 2026
    for m in re.finditer(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_pattern})[,]?\s+(\d{{4}})\b",
        text,
        re.IGNORECASE,
    ):
        mo = MONTH_NAMES[m.group(2).lower()]
        add_date(m.group(3), mo, m.group(1))

    return results


def resolve_dates(text: str, db_min: str, db_max: str) -> dict | None:
    """
    Try to resolve natural-language date expressions in `text`.

    Returns {"start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"} or None.

    Months without an explicit year are resolved using the DATASET year
    (derived from db_min), never the computer's current date.
    """
    text_l = text.lower().strip()
    ds_year = _dataset_year(db_min)   # e.g. 2026

    # 1. Complete dataset keywords
    for pat in COMPLETE_DATASET_PATTERNS:
        if re.search(pat, text_l):
            return {"start_date": db_min, "end_date": db_max}

    explicit_dates = _extract_explicit_dates(text)
    if len(explicit_dates) >= 2:
        return {"start_date": explicit_dates[0], "end_date": explicit_dates[1]}


    # 2. "This month" / "current month"
    #    → the month that contains db_max (i.e. the LATEST available month
    #    in the dataset), not the first month. The end date is clipped to
    #    db_max since the dataset has no data past that point.
    if re.search(r"\b(this|current)\s+month\b", text_l):
        db_end_date = datetime.date.fromisoformat(db_max)
        first = db_end_date.replace(day=1)
        last  = _last_day(first.year, first.month)
        if last > db_end_date:
            last = db_end_date
        return {"start_date": str(first), "end_date": str(last)}

    # 3. "Last month" / "previous month"
    #    → the month before the dataset's LATEST month (db_max), not the
    #    month before the dataset's start. If that month falls entirely
    #    outside the dataset (no overlap with db_min..db_max), the relative
    #    date cannot be resolved reliably — return None so the caller falls
    #    back to asking the user for clarification instead of returning a
    #    date range outside the dataset.
    if re.search(r"\b(last|previous)\s+month\b", text_l):
        db_start_date = datetime.date.fromisoformat(db_min)
        db_end_date   = datetime.date.fromisoformat(db_max)
        current_first   = db_end_date.replace(day=1)
        last_prev_end   = current_first - datetime.timedelta(days=1)
        last_prev_start = last_prev_end.replace(day=1)

        if last_prev_end < db_start_date:
            return None

        if last_prev_start < db_start_date:
            last_prev_start = db_start_date

        return {"start_date": str(last_prev_start), "end_date": str(last_prev_end)}

    # 4. Named month with EXPLICIT year: "April 2026", "April 2027"
    #    Pattern: <month_name> <4-digit-year>  or  <4-digit-year>-<month>
    explicit_month_year = re.search(
        r"\b("
        + "|".join(MONTH_NAMES.keys())
        + r")\s+(\d{4})\b",
        text_l,
    )
    if explicit_month_year:
        month_name = explicit_month_year.group(1)
        month_num  = MONTH_NAMES[month_name]
        year       = int(explicit_month_year.group(2))
        first = datetime.date(year, month_num, 1)
        last  = _last_day(year, month_num)
        return {"start_date": str(first), "end_date": str(last)}

    # 4b. Month RANGE: "April to May", "April through May", "from April to May",
    #     "between April and May"  → first day of first month … last day of second month
    month_range = re.search(
        r"(?:from\s+)?(?:between\s+)?(\b"
        + "|".join(MONTH_NAMES.keys())
        + r"\b)\s*(?:to|through|thru|till|until|and|-)\s*(\b"
        + "|".join(MONTH_NAMES.keys())
        + r"\b)",
        text_l,
    )
    if month_range:
        m1_name = month_range.group(1)
        m2_name = month_range.group(2)
        m1_num = MONTH_NAMES[m1_name]
        m2_num = MONTH_NAMES[m2_name]
        # Both months are resolved within the SAME dataset year - never
        # reorder the months or assume a year boundary. If the end month is
        # actually before the start month (e.g. "May to April"), this
        # deliberately produces start > end so the centralized date
        # validator rejects it with a clear "invalid range" message instead
        # of silently guessing what the user meant.
        first = datetime.date(ds_year, m1_num, 1)
        last = _last_day(ds_year, m2_num)
        return {"start_date": str(first), "end_date": str(last)}

    # 5. Named month WITHOUT explicit year → use DATASET year
    implicit_month = re.search(
        r"\b(?:in|during|entire|complete|for\s+)?\s*("
        + "|".join(MONTH_NAMES.keys())
        + r")\b",
        text_l,
    )
    if implicit_month:
        month_name = implicit_month.group(1)
        month_num  = MONTH_NAMES[month_name]
        first = datetime.date(ds_year, month_num, 1)
        last  = _last_day(ds_year, month_num)
        return {"start_date": str(first), "end_date": str(last)}

    # 6. Explicit date formats
    if len(explicit_dates) == 1:
        return {"start_date": explicit_dates[0], "end_date": explicit_dates[0]}

    return None


def validate_date_range(start_date: str, end_date: str, db_min: str, db_max: str) -> str | None:
    """
    Validate date range in this order:
      5. Date format
      6. Logical date order (checked BEFORE the dataset range so a reversed
         range - e.g. "May to April" - is never misreported as "outside the
         dataset" just because reordering it would land outside the data)
      7. Database date range

    Returns a clean, user-facing error message, or None if all valid.
    Never exposes the internally-parsed date values to the user.
    """
    # 5. Format validation
    try:
        start = datetime.date.fromisoformat(start_date)
        end   = datetime.date.fromisoformat(end_date)
    except (ValueError, TypeError):
        return "The provided date format is invalid. Please use DD/MM/YYYY or YYYY-MM-DD."

    # 6. Logical order
    if start > end:
        return "The provided date range is invalid. The start date cannot be greater than the end date."

    db_start = datetime.date.fromisoformat(db_min)
    db_end   = datetime.date.fromisoformat(db_max)

    # 7. Database range
    if end < db_start or start > db_end:
        return (
            f"There is no recorded data for that period. "
            f"Data is available from {_display_date(db_min)} to {_display_date(db_max)}; "
            f"ask again with a period in that range."
        )

    return None  # valid


# Central resolver implementation. Numeric dates use COSMOS_DATE_FORMAT when
# configured (DMY or MDY); otherwise an ambiguous day/month pair is rejected.
@dataclass(frozen=True)
class DateRangeResolution:
    start_date: str | None
    end_date: str | None
    resolution_type: str
    original_expression: str
    timezone: str | None
    validation_status: str
    message: str | None = None


def application_today(timezone: str | None = None, now: datetime.datetime | None = None) -> datetime.date:
    """Current application date in configured zone; unset zone uses host-local date."""
    zone_name = timezone or os.environ.get("COSMOS_PLANT_TIMEZONE") or None
    if now is not None:
        if zone_name:
            zone = ZoneInfo(zone_name)
            if now.tzinfo is None:
                return now.date()
            return now.astimezone(zone).date()
        return now.date()
    if zone_name:
        try:
            return datetime.datetime.now(ZoneInfo(zone_name)).date()
        except ZoneInfoNotFoundError:
            raise ValueError("COSMOS_PLANT_TIMEZONE is not a valid IANA timezone.") from None
    return datetime.date.today()


def _date_format_policy(value: str | None = None) -> str | None:
    policy = (value if value is not None else os.environ.get("COSMOS_DATE_FORMAT", "")).strip().upper()
    if not policy:
        return None
    if policy not in {"DMY", "MDY"}:
        raise ValueError("COSMOS_DATE_FORMAT must be DMY or MDY.")
    return policy


def _numeric_date(day_or_month_a, day_or_month_b, year, policy):
    a, b, y = int(day_or_month_a), int(day_or_month_b), int(year)
    if policy == "MDY":
        month, day = a, b
    elif policy == "DMY":
        day, month = a, b
    elif a > 12 and b <= 12:
        day, month = a, b
    elif b > 12 and a <= 12:
        month, day = a, b
    elif a == b:
        day = month = a
    else:
        if a <= 12 and b <= 12:
            return None, "ambiguous"
        return None, "invalid"
    try:
        return datetime.date(y, month, day), None
    except ValueError:
        return None, "invalid"


def _explicit_date_tokens(text: str, policy: str | None):
    """Return (position, date-or-None, error, year-was-explicit) tokens."""
    tokens = []
    occupied = []

    def add(match, year, month, day, has_year=True):
        try:
            value = datetime.date(int(year), int(month), int(day))
            tokens.append((match.start(), value, None, has_year))
        except (ValueError, OverflowError):
            tokens.append((match.start(), None, "invalid", has_year))
        occupied.append(match.span())

    for m in re.finditer(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        add(m, m.group(1), m.group(2), m.group(3))
    for m in re.finditer(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})\b", text):
        value, error = _numeric_date(m.group(1), m.group(2), m.group(3), policy)
        tokens.append((m.start(), value, error, True)); occupied.append(m.span())

    months = "|".join(sorted(MONTH_NAMES, key=len, reverse=True))
    # Month day [year], e.g. January 2, 2026 or Jan 2.
    patterns = [
        (rf"\b({months})\s+(\d{{1,2}})(?:st|nd|rd|th)?[,]?(?:\s+(\d{{4}}))?\b", "mdy"),
        # The day must not be the numeric part of a name token such as machine "VC-9" ("VC-9 March 2025").
        (rf"(?<![A-Za-z0-9][-_./])(?<![A-Za-z])\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({months})(?:[,]?\s+(\d{{4}}))?\b", "dmy"),
        (rf"\b(\d{{4}})\s+({months})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", "ymd"),
    ]
    for pattern, order in patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            if any(a <= m.start() < b for a, b in occupied):
                continue
            if order == "mdy":
                month, day, year = MONTH_NAMES[m.group(1).lower()], int(m.group(2)), m.group(3)
            elif order == "dmy":
                day, month, year = int(m.group(1)), MONTH_NAMES[m.group(2).lower()], m.group(3)
            else:
                year, month, day = m.group(1), MONTH_NAMES[m.group(2).lower()], int(m.group(3))
            if year:
                add(m, year, month, day)
            else:
                tokens.append((m.start(), (int(month), int(day)), None, False)); occupied.append(m.span())
    tokens.sort(key=lambda item: item[0])
    return tokens


def _shift_month(day: datetime.date, delta: int) -> datetime.date:
    index = day.year * 12 + day.month - 1 + delta
    year, month0 = divmod(index, 12)
    return datetime.date(year, month0 + 1, 1)


_MONTH_ALT = (r"january|february|march|april|may|june|july|august|september|october|november|december|"
              r"jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec")


def _normalize_month_year(text: str) -> str:
    """'last March (2025)' / 'March, 2025' -> 'March 2025': an explicit year always wins over 'last'/'this'."""
    text = re.sub(rf"\b(?:last|previous|this|past)\s+((?:{_MONTH_ALT})\b\.?)\s*[(,]?\s*(\d{{4}})\s*\)?",
                  r"\1 \2", text, flags=re.I)
    # "November 5 to 11, 2026" / "Nov 5 and Dec 2, 2026": the trailing year belongs to both endpoints.
    text = re.sub(rf"\b((?:{_MONTH_ALT})\b\.?)\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*(to|through|thru|till|until|and|-|–|—)"
                  rf"\s*(?:((?:{_MONTH_ALT})\b\.?)\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s+(\d{{4}})\b",
                  lambda m: f"{m.group(1)} {m.group(2)} {m.group(6)} {m.group(3)} {m.group(4) or m.group(1)} "
                            f"{m.group(5)} {m.group(6)}", text, flags=re.I)
    return re.sub(rf"\b((?:{_MONTH_ALT})\b\.?)\s*[(,]\s*(\d{{4}})\s*\)?", r"\1 \2", text, flags=re.I)


def resolve_date_range(text: str, db_min: str, db_max: str, *, reference_date=None,
                       timezone: str | None = None, date_format: str | None = None,
                       context_date: str | datetime.date | None = None) -> DateRangeResolution:
    """Resolve one user expression to an auditable date-range object."""
    q = _normalize_month_year(str(text or "").strip())
    low = q.casefold()
    today = reference_date or application_today(timezone)
    if isinstance(today, str):
        today = datetime.date.fromisoformat(today)
    zone_name = timezone or os.environ.get("COSMOS_PLANT_TIMEZONE") or None
    try:
        policy = _date_format_policy(date_format)
    except ValueError as exc:
        return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid", str(exc))
    # An explicit time scope is more specific than a broad modifier such as
    # "overall" or "complete dataset". Preserve explicit dates, named
    # calendar periods, and relative periods before considering full history.
    explicit_tokens = _extract_explicit_dates(q, date_format=policy)
    month_year_tokens = re.findall(r"\b(" + "|".join(sorted(MONTH_NAMES, key=len, reverse=True)) +
                                   r")\s+\d{4}\b", low)
    has_explicit_range = ((len(explicit_tokens) >= 2 or len(month_year_tokens) >= 2) and bool(re.search(
        r"\b(?:from|between|since|starting|beginning)\b|\bto\b|\bthrough\b|\buntil\b|\bthroughout\b|[–—]",
        low)))
    # A pair of full day/month/year dates takes precedence over the month/year
    # range parser below. Otherwise "between 23 September 2025 and 28 October
    # 2025" sees the word "and" between the month-year tokens and expands to
    # whole months, silently discarding both requested day boundaries.
    if len(explicit_tokens) >= 2 and has_explicit_range:
        try:
            return _range(datetime.date.fromisoformat(explicit_tokens[0]),
                          datetime.date.fromisoformat(explicit_tokens[-1]),
                          "explicit_range", q, zone_name, today)
        except ValueError:
            return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid",
                                       "The requested date is not a valid calendar date.")
    complete = any(re.search(p, low) for p in COMPLETE_DATASET_PATTERNS)
    explicit_single_month = bool(re.search(r"\b(" + "|".join(sorted(MONTH_NAMES, key=len, reverse=True)) + r")\b", low))
    relative_scope = bool(re.search(
        r"\b(today|yesterday|tomorrow|day before yesterday|two days ago)\b|"
        r"\b(?:this|current|last|previous|past|next)\s+(?:week|month|quarter|year)\b|"
        + _LAST_N_PATTERN + r"|"
        r"\b(beginning|start)\s+of\s+(?:this|current|last|previous)\s+(?:month|year)\b",
        low))
    has_any_explicit_scope = bool(explicit_tokens or month_year_tokens or explicit_single_month or relative_scope)
    if complete and not (has_explicit_range or has_any_explicit_scope):
        return DateRangeResolution(db_min, db_max, "complete_dataset", q, zone_name, "valid")
    # "the latest available day", "most recent recorded date": the newest day with records in the dataset.
    if re.search(r"\b(?:latest|most\s+recent|last|newest)\s+(?:available|recorded)\s+(?:\w+\s+)?(?:day|date)\b", low):
        return DateRangeResolution(db_max, db_max, "latest_available_day", q, zone_name, "valid")

    # "Entire month" is common as a clarification reply. Reuse a date already
    # attached to the pending request to select that calendar month; without
    # one, use the current application month. Never reuse unrelated chat state.
    if re.search(r"\b(entire|whole|full)\s+month\b", low):
        anchor = context_date or today
        if isinstance(anchor, str):
            try:
                anchor = datetime.date.fromisoformat(anchor)
            except ValueError:
                return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid",
                                           "The pending request contains an invalid context date.")
        start = anchor.replace(day=1)
        return _range(start, _last_day(anchor.year, anchor.month), "relative_range", q, zone_name, today)

    # A named calendar year ("during 2026", "in 2026") is a full-year
    # request. Restrict the pattern to explicit year-introducing words so a
    # year inside a named or ISO date cannot swallow the date's month/day.
    # A range of whole calendar years: "2023-2026", "2023 to 2025", "in 2023 and 2024".
    year_span = re.search(r"\b((?:19|20)\d{2})\s*(?:-|–|—|to|through|thru|until|and)\s*((?:19|20)\d{2})\b", low)
    if year_span and not month_year_tokens and not explicit_tokens:
        y1, y2 = int(year_span.group(1)), int(year_span.group(2))
        end = datetime.date(y2, 12, 31)
        if datetime.date(y2, 1, 1) <= today < end:
            end = today                       # a span ending in the current year stops at today
        return _range(datetime.date(y1, 1, 1), end, "explicit_range", q, zone_name, today)
    # the year must stand alone: "for 2026" is the year, "for 2026-11-12" / "for 2026/11/12" is one day
    year_period = re.search(r"\b(?:during|in|throughout|year|of|over|for|across|within)\s+(\d{4})\b(?![-/.]\d)", low)
    if year_period:
        year = int(year_period.group(1))
        try:
            end = datetime.date(year, 12, 31)
            if datetime.date(year, 1, 1) <= today < end:
                end = today          # the current year runs up to today, as a span of years ending this year does
            return _range(datetime.date(year, 1, 1), end, "explicit_range", q, zone_name, today)
        except ValueError:
            return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid",
                                       "The requested year is outside the supported calendar range.")

    # Idiomatic boundary phrases are resolved as a single deterministic range.
    if re.search(r"\b(beginning|start)\s+of\s+(this|current)\s+month\b", low):
        start = today.replace(day=1)
        end = today
        return _range(start, end, "relative_range", q, zone_name, today)
    if re.search(r"\b(beginning|start)\s+of\s+(this|current)\s+year\b", low):
        return _range(datetime.date(today.year, 1, 1), today, "relative_range", q, zone_name, today)
    if re.search(r"\b(beginning|start)\s+of\s+(last|previous)\s+month\b", low) and re.search(r"\btoday\b", low):
        prior = _shift_month(today, -1)
        return _range(prior, today, "relative_range", q, zone_name, today)
    if re.search(r"\b(beginning|start)\s+of\s+(last|previous)\s+year\b", low) and re.search(r"\btoday\b", low):
        return _range(datetime.date(today.year - 1, 1, 1), today, "relative_range", q, zone_name, today)

    relative_endpoints = []
    endpoint_patterns = (
        (r"day before yesterday|two days ago", 2),
        (r"yesterday", 1),
        (r"today", 0),
        (r"tomorrow", -1),
    )
    for pattern, offset in endpoint_patterns:
        for match in re.finditer(rf"\b(?:{pattern})\b", low):
            relative_endpoints.append((match.start(), today + datetime.timedelta(days=-offset)))
    relative_endpoints.sort(key=lambda item: item[0])
    if len(relative_endpoints) >= 2 and re.search(r"\b(from|between)\b", low):
        return _range(relative_endpoints[0][1], relative_endpoints[-1][1], "relative_range", q, zone_name, today)

    # Relative single dates and calendar periods.
    rel = None
    if re.search(r"\bday before yesterday\b|\btwo days ago\b", low):
        d = today - datetime.timedelta(days=2); rel = (d, d, "relative_date")
    elif re.search(r"\byesterday\b", low):
        d = today - datetime.timedelta(days=1); rel = (d, d, "relative_date")
    elif re.search(r"\btoday\b", low):
        rel = (today, today, "relative_date")
    elif re.search(r"\btomorrow\b", low):
        d = today + datetime.timedelta(days=1); rel = (d, d, "future_range")
    elif re.search(_LAST_N_PATTERN, low) and not (explicit_single_month or month_year_tokens or explicit_tokens):
        # ("the last 2 weeks of October" names a month: the month rules below decide, as before)
        rel = (_last_n_start(re.search(_LAST_N_PATTERN, low), today), today, "relative_range")
    elif re.search(r"\b(this|current|last|previous|past|next)\s+week\b", low):
        monday = today - datetime.timedelta(days=today.weekday())
        if re.search(r"\b(next)\s+week\b", low):
            rel = (monday + datetime.timedelta(days=7), monday + datetime.timedelta(days=13), "future_range")
        elif re.search(r"\b(last|previous|past)\s+week\b", low):
            rel = (monday - datetime.timedelta(days=7), monday - datetime.timedelta(days=1), "relative_range")
        else:
            rel = (monday, today, "relative_range")
    elif re.search(r"\b(this|current|last|previous|next)\s+month\b", low):
        start = today.replace(day=1)
        if re.search(r"\b(next)\s+month\b", low):
            nxt = _shift_month(today, 1); rel = (nxt, _last_day(nxt.year, nxt.month), "future_range")
        elif re.search(r"\b(last|previous)\s+month\b", low):
            end = start - datetime.timedelta(days=1); rel = (end.replace(day=1), end, "relative_range")
        else:
            rel = (start, today, "relative_range")
    elif re.search(r"\b(this|current|last|previous|next)\s+year\b", low):
        if re.search(r"\b(next)\s+year\b", low):
            y = today.year + 1; rel = (datetime.date(y, 1, 1), datetime.date(y, 12, 31), "future_range")
        elif re.search(r"\b(last|previous)\s+year\b", low):
            y = today.year - 1; rel = (datetime.date(y, 1, 1), datetime.date(y, 12, 31), "relative_range")
        else:
            rel = (datetime.date(today.year, 1, 1), today, "relative_range")
    elif re.search(r"\b(current|this|last|previous|next)\s+quarter\b", low):
        qnum = (today.month - 1) // 3
        qstart = datetime.date(today.year, qnum * 3 + 1, 1)
        if re.search(r"\bnext\s+quarter\b", low):
            qstart = _shift_month(qstart, 3); end = _last_day(qstart.year, qstart.month + 2) if qstart.month <= 10 else datetime.date(qstart.year + 1, 3, 31)
            rel = (qstart, end, "future_range")
        elif re.search(r"\b(last|previous)\s+quarter\b", low):
            qstart = _shift_month(qstart, -3); end = _last_day(qstart.year, qstart.month + 2) if qstart.month <= 10 else datetime.date(qstart.year + 1, 3, 31)
            rel = (qstart, end, "relative_range")
        else:
            rel = (qstart, today, "relative_range")
    if rel:
        return _range(rel[0], rel[1], rel[2], q, zone_name, today)

    month_year_pattern = r"\b(" + "|".join(sorted(MONTH_NAMES, key=len, reverse=True)) + r")\s+(\d{4})\b"
    month_years = list(re.finditer(month_year_pattern, low))
    # Check a month-to-month year-qualified range before the single-month
    # case. Otherwise "April 2025 to May 2025" returns at the first token.
    if len(month_years) >= 2:
        first_token, last_token = month_years[0], month_years[-1]
        between = low[first_token.end():last_token.start()]
        if re.search(r"\b(?:to|through|thru|till|until|and)\b|[-–—]", between):
            start_month, start_year = MONTH_NAMES[first_token.group(1)], int(first_token.group(2))
            end_month, end_year = MONTH_NAMES[last_token.group(1)], int(last_token.group(2))
            try:
                start = datetime.date(start_year, start_month, 1)
                end = _last_day(end_year, end_month)
            except ValueError:
                return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid",
                                           "The date is not a valid calendar date.")
            return _range(start, end, "explicit_range", q, zone_name, today)
    month_year = month_years[0] if month_years else None
    # A day directly before "Month YYYY" ("9 March 2025") - but not the digits of a name token ("VC-9 March 2025").
    preceding_day = bool(month_year and re.search(r"(?<![a-z0-9][-_./])(?<![a-z])\b\d{1,2}(?:st|nd|rd|th)?\s+$",
                                                  low[:month_year.start()]))
    if month_year and not preceding_day:
        month, year = MONTH_NAMES[month_year.group(1)], int(month_year.group(2))
        first = datetime.date(year, month, 1)
        return _range(first, _month_to_date(first, _last_day(year, month), today), "explicit_range", q, zone_name, today)

    # Explicit formats and ranges. Yearless named endpoints inherit the year
    # from the other endpoint; a lone named date uses the dataset year.
    tokens = _explicit_date_tokens(q, policy)
    if any(t[2] == "ambiguous" for t in tokens):
        return DateRangeResolution(None, None, "unresolved", q, zone_name, "ambiguous",
                                   "That numeric date can mean either day/month or month/day. Please clarify the date order.")
    if any(t[2] == "invalid" for t in tokens):
        return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid", "The date is not a valid calendar date.")

    values = [t[1] for t in tokens]
    if values:
        full = [v for v in values if isinstance(v, datetime.date)]
        partial = [v for v in values if isinstance(v, tuple)]
        year = full[-1].year if full else datetime.date.fromisoformat(db_min).year
        try:
            parsed = [v if isinstance(v, datetime.date) else datetime.date(year, v[0], v[1]) for v in values]
        except ValueError:
            return DateRangeResolution(None, None, "invalid", q, zone_name, "invalid",
                                       "The date is not a valid calendar date.")
        resolution_type = "explicit_range" if len(parsed) > 1 else "explicit_date"
        return _range(parsed[0], parsed[-1], resolution_type, q, zone_name, today)

    month_names = "|".join(sorted(MONTH_NAMES, key=len, reverse=True))
    month_range = re.search(rf"\b(?:from\s+)?(?:between\s+)?({month_names})\s+(?:to|through|thru|till|until|and|-)\s+({month_names})\b", low)
    if month_range:
        year = datetime.date.fromisoformat(db_min).year
        start_month = MONTH_NAMES[month_range.group(1)]
        end_month = MONTH_NAMES[month_range.group(2)]
        start = datetime.date(year, start_month, 1)
        end = _last_day(year, end_month)
        return _range(start, end, "explicit_range", q, zone_name, today)

    # A named month alone uses the latest dataset's year for compatibility
    # with existing COSMOS behavior; relative calendar terms use today's date.
    m = re.search(r"\b(" + "|".join(sorted(MONTH_NAMES, key=len, reverse=True)) + r")\b", low)
    if m:
        month = MONTH_NAMES[m.group(1)]
        first = datetime.date.fromisoformat(db_min).replace(year=datetime.date.fromisoformat(db_max).year,
                                                            month=month, day=1)
        return _range(first, _month_to_date(first, _last_day(first.year, month), today), "relative_range", q, zone_name,
                      today)
    return DateRangeResolution(None, None, "unresolved", q, zone_name, "unresolved")


# "last 2 weeks", "past 14 days", "last two weeks", "previous 3 months", "last fortnight": a span ending today, as
# "last 7 days" / "last 30 days" (the only two counts understood before 2026-11-23) already were.
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                 "ten": 10, "eleven": 11, "twelve": 12, "fourteen": 14, "fifteen": 15, "twenty": 20, "thirty": 30,
                 "sixty": 60, "ninety": 90, "couple of": 2, "a couple of": 2}
_LAST_N_PATTERN = (r"\b(?:last|past|previous|recent)\s+(?:(\d{1,3}|" +
                   "|".join(sorted((re.escape(w) for w in _NUMBER_WORDS), key=len, reverse=True)) +
                   r")\s+(days?|weeks?|months?)|(fortnight))\b")


def _last_n_start(match, today):
    """First day of "the last N days/weeks/months" ending today (today counts as the last day)."""
    if match.group(3):                                   # "last fortnight"
        return today - datetime.timedelta(days=13)
    count = int(match.group(1)) if match.group(1).isdigit() else _NUMBER_WORDS[match.group(1)]
    unit = match.group(2).rstrip("s")
    if unit == "day":
        return today - datetime.timedelta(days=max(count, 1) - 1)
    if unit == "week":
        return today - datetime.timedelta(days=7 * max(count, 1) - 1)
    month = today.month - count                          # "last 3 months" on 23 Nov: 24 Aug - 23 Nov
    year = today.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    day = min(today.day, _last_day(year, month).day)
    return datetime.date(year, month, day) + datetime.timedelta(days=1)


def _month_to_date(first, last, today):
    """A named month that is still running ("for November" on 23 November) means its first day to today, as "this
    month" does - not the whole month, which was refused as "includes future dates" (product decision 2026-11-23).
    A month entirely in the future keeps its last day (and is still refused as future)."""
    return today if first <= today < last else last


def _range(start, end, kind, original, zone, today):
    status ="future" if start > today or end > today else "valid"
    msg = "The requested period includes future dates; choose a valid historical date range." if status == "future" else None
    return DateRangeResolution(start.isoformat(), end.isoformat(), kind, original, zone, status, msg)


def resolve_dates(text: str, db_min: str, db_max: str, *, reference_date=None,
                  timezone: str | None = None, date_format: str | None = None,
                  context_date: str | datetime.date | None = None) -> dict | None:
    result = resolve_date_range(text, db_min, db_max, reference_date=reference_date,
                                timezone=timezone, date_format=date_format, context_date=context_date)
    if result.validation_status in {"valid", "future"} and result.start_date and result.end_date:
        return {"start_date": result.start_date, "end_date": result.end_date}
    return None


def _extract_explicit_dates(text: str, date_format: str | None = None) -> list[str]:
    tokens = _explicit_date_tokens(str(text or ""), _date_format_policy(date_format))
    return [token[1].isoformat() for token in tokens if isinstance(token[1], datetime.date)]


def detect_invalid_date_strings(text: str) -> str | None:
    result = resolve_date_range(text, "1900-01-01", "9999-12-31")
    if result.validation_status == "invalid":
        return f"Invalid calendar date in '{text}'. Please enter a real date."
    if result.validation_status == "ambiguous":
        return result.message
    return None


def _display_date(iso: str) -> str:
    """'2026-11-17' -> '17-Nov-2026' (unchanged if it is not an ISO date)."""
    try:
        return datetime.date.fromisoformat(str(iso)[:10]).strftime("%d-%b-%Y")
    except ValueError:
        return str(iso)


def validate_date_range(start_date: str, end_date: str, db_min: str, db_max: str,
                        *, reference_date=None, timezone: str | None = None) -> str | None:
    try:
        start = datetime.date.fromisoformat(start_date)
        end = datetime.date.fromisoformat(end_date)
        today = reference_date or application_today(timezone)
        if isinstance(today, str): today = datetime.date.fromisoformat(today)
    except (ValueError, TypeError):
        return "The provided date is invalid. Please enter a valid calendar date."
    if start > end:
        return "The provided date range is invalid. The start date cannot be greater than the end date."
    if start > today or end > today:
        # "future dates" is matched by the caller to reopen the period picker
        return (f"That period includes future dates. I can't forecast - I only report recorded machine data. "
                f"Data is available from {_display_date(db_min)} to {_display_date(min(db_max, today.isoformat()))}; "
                f"choose a period in that range below.")
    db_start, db_end = datetime.date.fromisoformat(db_min), datetime.date.fromisoformat(db_max)
    if end < db_start or start > db_end:
        return (f"There is no recorded data for that period. Data is available from {_display_date(db_min)} to "
                f"{_display_date(db_max)}; ask again with a period in that range.")
    return None


# Date words a misspelling is corrected to ("yestarday" -> "yesterday"). Only words of 5+ letters: short words
# ("week", "last") are too close to ordinary words ("weak", "list") to correct safely.
_DATE_WORDS = ("yesterday", "today", "tomorrow", "month", "previous", "fortnight", "quarter",
               "january", "february", "march", "april", "june", "july", "august", "september", "october",
               "november", "december", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# real words that merely look like a date word and must never be "corrected"
_NOT_DATE_TYPOS = {"match", "matches", "mouth", "months", "todays", "current", "currently", "marching", "monthly",
                   "quarters", "quarterly", "sunny", "monday's", "friday's"}


def correct_date_typos(text: str) -> str:
    """The question with misspelt date words corrected ("production of hmc2 yestarday" -> "... yesterday"), so a
    typo is never read as "no period" and silently answered for the complete history. Only a unique close match is
    corrected; machine names, numbers and other words are left as written."""
    from llm.fuzzy_match import best_matches
    if not text:
        return text

    def fix(m):
        word = m.group(0)
        low = word.casefold()
        if (len(low) < 5 or low in _DATE_WORDS or low in _NOT_DATE_TYPOS or any(ch.isdigit() for ch in low)):
            return word
        matches = best_matches(low, _DATE_WORDS)
        if not matches or (len(matches) > 1 and matches[0][1] - matches[1][1] < 0.05):
            return word                                            # nothing close, or no single best match
        target = matches[0][0]
        if low.startswith(target) or target.startswith(low):      # another form of the word, not a typo
            return word
        return target
    return re.sub(r"[A-Za-z']+", fix, text)
