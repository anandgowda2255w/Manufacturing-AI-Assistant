"""Structured result model shared by every P2 calculation.

States (master-instruction section 4, plus INVALID_INPUT for rejected requests):

SUCCESS      actual data is available and the calculation is complete.
PARTIAL      some inputs are available but the requested result cannot be
             fully established (the ``data`` that exists is returned, and
             ``is_final`` is False).
NO_DATA      the query completed and found no matching records.
UNAVAILABLE  a required source or service is not connected / cannot be read.
STALE        data exists but is too old to represent the requested current state.
ERROR        the operation failed unexpectedly.
INVALID_INPUT the request itself is invalid (unknown machine, bad window ...).

A numeric zero is only ever a SUCCESS value. It is never used to stand for
NO_DATA, UNAVAILABLE, STALE, ERROR or INVALID_INPUT.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class Status(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"
    NO_DATA = "NO_DATA"
    UNAVAILABLE = "UNAVAILABLE"
    STALE = "STALE"
    ERROR = "ERROR"
    INVALID_INPUT = "INVALID_INPUT"


class DataClass(str, Enum):
    """What kind of data a result is built from. Historical data is never
    presented as live data (master instruction section 5)."""
    HISTORICAL = "historical"
    CURRENT = "current"
    MIXED = "mixed"
    NONE = "none"


@dataclass
class Result:
    status: Status
    data: Optional[Dict[str, Any]] = None
    message: str = ""
    reason_code: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    data_class: DataClass = DataClass.HISTORICAL
    is_final: bool = True
    source: Optional[str] = None
    window_start: Optional[datetime] = None
    window_end: Optional[datetime] = None

    # ---- constructors -------------------------------------------------
    @classmethod
    def success(cls, data: Dict[str, Any], *, source: str = "", warnings=None,
                data_class: DataClass = DataClass.HISTORICAL, window=None,
                message: str = "") -> "Result":
        ws, we = window if window else (None, None)
        return cls(Status.SUCCESS, data, message, None, list(warnings or []),
                   data_class, True, source, ws, we)

    @classmethod
    def partial(cls, data: Dict[str, Any], reason_code: str, message: str, *,
                source: str = "", warnings=None,
                data_class: DataClass = DataClass.MIXED, window=None) -> "Result":
        ws, we = window if window else (None, None)
        return cls(Status.PARTIAL, data, message, reason_code,
                   list(warnings or []), data_class, False, source, ws, we)

    @classmethod
    def no_data(cls, message: str, *, reason_code: str = "NO_MATCHING_RECORDS",
                source: str = "", window=None,
                data_class: DataClass = DataClass.HISTORICAL) -> "Result":
        ws, we = window if window else (None, None)
        return cls(Status.NO_DATA, None, message, reason_code, [], data_class,
                   True, source, ws, we)

    @classmethod
    def unavailable(cls, message: str, *, reason_code: str = "SOURCE_UNAVAILABLE",
                    source: str = "", data_class: DataClass = DataClass.NONE,
                    window=None) -> "Result":
        ws, we = window if window else (None, None)
        return cls(Status.UNAVAILABLE, None, message, reason_code, [],
                   data_class, False, source, ws, we)

    @classmethod
    def stale(cls, data: Dict[str, Any], message: str, *, reason_code="DATA_STALE",
              source: str = "") -> "Result":
        return cls(Status.STALE, data, message, reason_code, [],
                   DataClass.CURRENT, False, source)

    @classmethod
    def error(cls, message: str, *, reason_code: str = "EXECUTION_FAILURE",
              source: str = "") -> "Result":
        # A range refused before querying (daily views required) is unavailable data, not a failed read.
        status = Status.UNAVAILABLE if reason_code == "DAILY_VIEWS_REQUIRED_FOR_RANGE" else Status.ERROR
        return cls(status, None, message, reason_code, [], DataClass.NONE,
                   False, source)

    @classmethod
    def invalid(cls, message: str, *, reason_code: str = "INVALID_INPUT") -> "Result":
        return cls(Status.INVALID_INPUT, None, message, reason_code, [],
                   DataClass.NONE, False, None)

    # ---- views --------------------------------------------------------
    @property
    def ok(self) -> bool:
        return self.status == Status.SUCCESS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "reason_code": self.reason_code,
            "message": self.message,
            "data_class": self.data_class.value,
            "is_final": self.is_final,
            "source": self.source,
            "window": {
                "start": self.window_start.isoformat() if self.window_start else None,
                "end": self.window_end.isoformat() if self.window_end else None,
            },
            "warnings": list(self.warnings),
            "data": self.data,
        }

    def to_legacy_envelope(self) -> Dict[str, Any]:
        """Envelope used by the existing Assistant (``status`` is "success" or
        "error"). Only a complete SUCCESS maps to "success"; every other state
        is "error" with the precise state preserved in ``state``."""
        return {
            "status": "success" if self.status == Status.SUCCESS else "error",
            "state": self.status.value,
            "data": self.data,
            "message": self.message,
            "reason_code": self.reason_code,
            "warnings": list(self.warnings),
        }
