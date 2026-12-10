"""TEST-ONLY synthetic Dashboard-contract rows.

MFGAI itself has no simulation: machine data comes from the FactoryDB database (on the database server, written by the separate
machine simulator). Tests still need deterministic rows in the exact FactoryDB Dashboard format, so this source lives
here, outside the application. Values are derived from a hash of the machine id (a given id always yields the same
row) unless a scenario overrides them.

Scenario::

    {"as_of": "2026-10-16T09:00:00",
     "machines": {"<machineid>": {"machine_name": "...", "status": "11", "...any dashboard column...": "..."}}}
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from factory_data.dashboard_contract import DASHBOARD_COLUMNS, format_duration
from factory_data.dashboard_source import DashboardFetch
from factory_data.machine_state import STATE_CODE_ALARM, STATE_CODE_IDLE, STATE_CODE_OFFLINE, STATE_CODE_WORKING

#: downtime names that appear in the FactoryDB UI sample data (Factory_UI constants.js)
DEFAULT_DOWNTIME_NAMES = {"2": "Setting Time(M2)", "6": "Wait for Tool(M6)", "11": "First Piece Approval(M11)"}
_ALARM_CODES = ("A0063\t2011", "101")          # the first appears in the UI alarm sample
VALID_STATUS_CODES = (STATE_CODE_WORKING, STATE_CODE_IDLE, STATE_CODE_ALARM, STATE_CODE_OFFLINE)


def _h(machine_id: str, salt: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{machine_id}|{salt}".encode()).digest()[:4], "big")


@dataclass(frozen=True)
class SyntheticMachine:
    machine_id: str
    machine_name: str
    group_name: str = "TEST-GROUP"
    brand_name: str = "TEST-BRAND"


class SyntheticDashboardSource:
    """Deterministic Dashboard-contract rows for tests (a DashboardSource)."""
    source_name = "test:synthetic-dashboard-rows"

    def __init__(self, catalog: Optional[Callable[[], Sequence[SyntheticMachine]]] = None,
                 scenario: Optional[Dict[str, Any]] = None, clock: Callable[[], datetime] = datetime.now):
        self._catalog = catalog
        self._scenario = scenario or {}
        self._clock = clock

    def machines(self) -> List[SyntheticMachine]:
        out: Dict[str, SyntheticMachine] = {}
        if self._catalog is not None:
            for m in self._catalog():
                out[m.machine_id] = m
        for mid, spec in (self._scenario.get("machines") or {}).items():
            base = out.get(mid)
            out[mid] = SyntheticMachine(mid, spec.get("machine_name") or (base.machine_name if base else mid))
        return sorted(out.values(), key=lambda m: m.machine_id)

    def fetch(self, machine_id: Optional[str] = None) -> DashboardFetch:
        ms = self.machines()
        if machine_id is not None:
            ms = [m for m in ms if m.machine_id == machine_id]
        as_of = self._scenario.get("as_of")
        return DashboardFetch([self._row(m) for m in ms], self.source_name,
                              datetime.fromisoformat(as_of) if as_of else self._clock())

    def _row(self, m: SyntheticMachine) -> Dict[str, Any]:
        spec = (self._scenario.get("machines") or {}).get(m.machine_id, {})
        mid = m.machine_id
        r = _h(mid, "status") % 100
        status = spec.get("status") or (STATE_CODE_WORKING if r < 55 else STATE_CODE_IDLE if r < 75
                                        else STATE_CODE_ALARM if r < 88 else STATE_CODE_OFFLINE)
        secs = 60 + _h(mid, "dur") % (5 * 3600)
        row: Dict[str, Any] = dict.fromkeys(DASHBOARD_COLUMNS)
        row.update({
            "groupname": m.group_name, "categoryname": "TEST", "inchargename": "TEST",
            "machineid": mid, "machinename": m.machine_name, "brandname": m.brand_name,
            "machinetype": "TEST", "spinldethreshold": None, "feedthreshold": None,
            "status": status, "commondtcode": "NA", "commondtduration": "00:00:00",
            "seldowntimetype": 0, "statusduration": format_duration(secs), "alarmcode": "-1",
            "alarmduration": "00:00:00", "spindlespeed": "0", "actualfeedrate": "0",
            "currentpartcount": str(_h(mid, "cur") % 120), "targetpartcount": "200",
            "mainprogramname": f"O{1000 + _h(mid, 'prg') % 9000}", "spindleoverride": "100",
            "feedoverride": "100", "productid": "NA", "operatorid": "NA",
        })
        if status == STATE_CODE_WORKING:
            row.update(spindlespeed=str(800 + _h(mid, "spd") % 3000), actualfeedrate=str(100 + _h(mid, "fd") % 900))
        elif status == STATE_CODE_IDLE:
            code = ("2", "6", "11")[_h(mid, "dt") % 3]
            row.update(commondtcode=code, seldowntimetype=3,
                       commondtduration=format_duration(secs + 3600 * (_h(mid, "cum") % 40)))
        elif status == STATE_CODE_ALARM:
            row.update(alarmcode=_ALARM_CODES[_h(mid, "al") % len(_ALARM_CODES)], alarmduration=format_duration(secs))
        else:                                                   # offline
            row.update(alarmcode=STATE_CODE_OFFLINE, alarmduration=format_duration(secs),
                       currentpartcount="0", targetpartcount="0")
        for k, v in spec.items():
            if k in DASHBOARD_COLUMNS:
                row[k] = v
        row["commondowntimename"] = DEFAULT_DOWNTIME_NAMES.get(str(row["commondtcode"]), "Others(999)")
        return {c: row[c] for c in DASHBOARD_COLUMNS}
