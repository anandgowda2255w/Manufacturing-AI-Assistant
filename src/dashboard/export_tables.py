"""Clean data tables for PDF and Excel exports.

The on-screen Data Table (dashboard.charts.build_detail_table) can carry every field a data source returns,
including internal ones (raw ERP codes, record IDs, true/false flags, internal machine IDs, microsecond
timestamps). Exports show only what a reader needs, in readable form. The rules are generic - they look at a
column's name style and values, never at a list of particular columns:

* Columns whose header is still a raw ``snake_case`` source field are internal when they end in ``_raw``,
  ``_id`` or ``_code``, or hold only true/false flags; other raw-named columns are kept with a readable header.
* Columns with no value in any row, and columns that repeat another column's values, are left out.
* Internal machine IDs are shown as the configured machine name; timestamps as ``YYYY-MM-DD HH:MM``; whole
  numbers without ``.0``; empty values as a dash (PDF) or an empty cell (Excel).

PDF tables also fit the page: at most PDF_MAX_COLUMNS columns (the table's own leading, most important ones) and
PDF_MAX_ROWS rows, with a note pointing to the Excel file for the rest. Excel keeps every row and useful column.
"""
from __future__ import annotations

import math
import numbers
import re
from typing import List, Tuple

import pandas as pd

PDF_MAX_COLUMNS = 10
PDF_MAX_ROWS = 100
EMPTY_TEXT = "—"

_RAW_NAME = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")          # lowercase/snake_case source field
_INTERNAL_SUFFIX = re.compile(r"_(?:raw|id|code)$")
_ISO_TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:?\d{2}|Z)?$")
_INTERNAL_MACHINE_ID = re.compile(r"^_[A-Z0-9]+$")
_WORD_CASE = {"id": "ID", "erp": "ERP", "oee": "OEE", "pct": "%", "qty": "Qty"}


_MINUTES_COLUMN = re.compile(r"^(.*)\(min\)\s*$")


def durations_as_hms(df: pd.DataFrame, keep_minutes: bool = False) -> pd.DataFrame:
    """Duration columns ("Downtime (min)", "Duration (min)", "Setup (min)") shown as FactoryDB shows them: hh:mm:ss
    (24 Nov 2026). The hours are padded to the column's widest value, so sorting the text column sorts by duration
    (a 105-hour week next to 11 hours reads "105:30:00" / "011:42:55"). ``keep_minutes`` keeps the minutes column
    right after it (Excel, for sums)."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return df
    out = df.copy()
    for column in list(out.columns):
        match = _MINUTES_COLUMN.match(str(column))
        if not match:
            continue
        seconds = [None if _is_empty(v) or isinstance(v, bool) or not isinstance(v, numbers.Real)
                   else int(round(float(v) * 60)) for v in out[column]]
        width = max([2] + [len(str(abs(s) // 3600)) for s in seconds if s is not None])

        def hms(s):
            if s is None:
                return None
            h, rest = divmod(abs(s), 3600)
            return f"{'-' if s < 0 else ''}{h:0{width}d}:{rest // 60:02d}:{rest % 60:02d}"
        position = list(out.columns).index(column)
        out.insert(position, f"{match.group(1).rstrip()} (hh:mm:ss)", [hms(s) for s in seconds])
        if not keep_minutes:
            out = out.drop(columns=[column])
    return out


def _is_empty(value) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return str(value).strip() in ("", "nan", "NaN", "None", "NaT", "[]", "{}", "-", EMPTY_TEXT)


def _is_flag(value) -> bool:
    return isinstance(value, bool) or str(value).strip() in ("True", "False")


def readable_header(name) -> str:
    """'completion_ratio' -> 'Completion Ratio'; a header that is already readable is kept as it is."""
    text = str(name)
    if not _RAW_NAME.match(text):
        return text
    return " ".join(_WORD_CASE.get(w, w.capitalize()) for w in text.split("_"))


def _machine_name(value):
    try:
        from llm.machine_resolver import get_resolver
        return get_resolver().get_name(str(value)) or value
    except Exception:
        return value


def _readable_value(value):
    if _is_empty(value):
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return int(value) if value.is_integer() else round(value, 2)
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d %H:%M") if (value.hour or value.minute) else value.strftime("%Y-%m-%d")
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}: {v}" for k, v in value.items())
    text = str(value)
    stamp = _ISO_TIMESTAMP.match(text.strip())
    if stamp:
        return stamp.group(1) if stamp.group(2) == "00:00" and "T00:00:00" in text and "." not in text \
            else f"{stamp.group(1)} {stamp.group(2)}"
    if _INTERNAL_MACHINE_ID.match(text.strip()):
        return _machine_name(text.strip())
    if text in ("True", "False"):
        return "Yes" if text == "True" else "No"
    return value


_NUMBER = re.compile(r"-?[\d,]*\.?\d+\s*%?")


def _all_numeric(values) -> bool:
    """True when every non-empty value is a number (or a formatted number such as "95.16%")."""
    present = [v for v in values if not _is_empty(v)]
    return bool(present) and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                 or bool(_NUMBER.fullmatch(str(v).strip())) for v in present)


def clean_export_table(df: pd.DataFrame, target: str = "pdf") -> Tuple[pd.DataFrame, List[str]]:
    """(cleaned table, notes for the reader). ``target`` is "pdf" (fits the page) or "excel" (complete)."""
    if df is None or df.empty:
        return df, []
    df = durations_as_hms(df, keep_minutes=(target == "excel"))
    keep = []
    for column in df.columns:
        name = str(column)
        values = list(df[column])
        if all(_is_empty(v) for v in values):
            continue                                            # no value in any row
        if _RAW_NAME.match(name) and (_INTERNAL_SUFFIX.search(name)
                                      or all(_is_flag(v) for v in values if not _is_empty(v))):
            continue                                            # internal source field or true/false flag
        keep.append(column)
    out = df[keep].copy()
    renamed = {}
    for column in out.columns:
        machine_ids = [v for v in out[column] if not _is_empty(v)]
        if machine_ids and all(_INTERNAL_MACHINE_ID.match(str(v).strip()) for v in machine_ids):
            renamed[column] = "Machine"                         # internal IDs are shown as machine names
        out[column] = out[column].map(_readable_value).astype(object)
    if renamed and "Machine" not in out.columns:
        out = out.rename(columns={next(iter(renamed)): "Machine"})
    # a column that repeats an earlier one (e.g. a display-name copy of the machine column) is left out
    seen, unique = {}, []
    for column in out.columns:
        signature = tuple("" if v is None else str(v) for v in out[column])
        # only text copies are left out: measures that happen to be equal (quality 100% = availability 100%,
        # OEE = performance) are separate figures and stay
        if signature in seen and not _all_numeric(out[column]):
            continue
        seen[signature] = column
        unique.append(column)
    out = out[unique]
    out.columns = [readable_header(c) for c in out.columns]

    notes = []
    if target == "pdf":
        if len(out) > 1:
            # a value that is the same in every row (e.g. the one machine of the report) is stated once
            constant = [c for c in out.columns if out[c].map(lambda v: "" if v is None else str(v)).nunique() == 1
                        and out[c].iloc[0] is not None]
            if constant and len(constant) < len(out.columns):
                notes.append("Same for every row: " + "; ".join(f"{c} {out[c].iloc[0]}" for c in constant) + ".")
                out = out[[c for c in out.columns if c not in constant]]
        if len(out.columns) > PDF_MAX_COLUMNS:
            hidden = len(out.columns) - PDF_MAX_COLUMNS
            out = out.iloc[:, :PDF_MAX_COLUMNS]
            notes.append(f"{hidden} more column{'s are' if hidden != 1 else ' is'} in the Excel export.")
        if len(out) > PDF_MAX_ROWS:
            notes.insert(0, f"Showing the first {PDF_MAX_ROWS} of {len(out)} rows; the Excel export has all of them.")
            out = out.head(PDF_MAX_ROWS)
        out = out.apply(lambda col: col.map(lambda v: EMPTY_TEXT if v is None else v))
    return out, notes
