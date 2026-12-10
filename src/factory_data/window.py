"""Period handling and FactoryDB daily-view naming.

FactoryDB rules reproduced
------------------------
* Daily view name = ``machineid.replace('-', '_').lower() + '_' + yyyymmdd``
  (``Utility.GetViewName``).
* Report queries filter ``startTime BETWEEN start AND end`` (inclusive on both
  ends) on the view of the calendar day of ``start`` (and of ``end`` when the
  day differs). FactoryDB supports at most two calendar days per call.
  MFGAI generalises this to every calendar day the window touches.
* Timestamps are naive server-local time (``DateTime.Now`` / ``timestamp``
  without zone). No time-zone conversion is performed anywhere.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List

_SAFE = re.compile(r"^[a-z0-9_]+$")


def view_name(machine_id: str, day: date | datetime) -> str:
    name = machine_id.replace("-", "_").lower() + "_" + day.strftime("%Y%m%d")
    if not _SAFE.match(name):
        raise ValueError(f"unsafe machine id for a view name: {machine_id!r}")
    return name


@dataclass(frozen=True)
class TimeWindow:
    start: datetime
    end: datetime

    def __post_init__(self):
        if self.start.tzinfo is not None or self.end.tzinfo is not None:
            raise ValueError("FactoryDB uses naive local timestamps; pass naive datetimes")
        if not self.end > self.start:
            raise ValueError("window end must be after window start")

    @property
    def seconds(self) -> int:
        return int((self.end - self.start).total_seconds())

    def days(self) -> List[date]:
        """Calendar days whose daily view the window touches."""
        first, last = self.start.date().toordinal(), self.end.date().toordinal()
        return [date.fromordinal(o) for o in range(first, last + 1)]

    def coverage_days(self) -> List[date]:
        """Dates containing requested time, excluding an exact exclusive-style midnight boundary.

        FactoryDB queries use inclusive timestamp bounds and date APIs represent an
        inclusive end date as midnight of the following day. That boundary still
        participates in the source query, but it is not a separate requested day
        for incomplete-coverage diagnostics.
        """
        last = self.end.date()
        if self.end.time() == datetime.min.time():
            last -= timedelta(days=1)
        if last < self.start.date():
            return []
        out, d = [], self.start.date()
        while d <= last:
            out.append(d)
            d += timedelta(days=1)
        return out
