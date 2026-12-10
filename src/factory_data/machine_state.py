"""Machine-state mapping (P2 Day 1, Task 1).

Verified FactoryDB representation
-------------------------------
* ``machinerealtime.status`` / ``machinerealtimehistory.status`` are TEXT.
* ``'11'`` running, ``'12'`` idle/downtime, ``'13'`` alarm
  (FactoryWebAPI ... ``GetDowntime`` uses '12', ``GetAlarmStatusTime`` uses '13',
  ``GetTimeAndPartCountDetailsMaterilizedView`` uses '11' for operation time).
* ``'B'`` = machine unavailable / offline. It is written by the script
  app when the reported power time is 'B' and by the heartbeat that fills
  machines when no MQTT message arrives (MqttServerClass.cs).
* ``'NA'`` is a "not available" sentinel used in several value columns.
* The FactoryDB UI (utils.js ``getMachineStatus``) labels every other value as
  OFFLINE. MFGAI deliberately does NOT do that: an unrecognised or missing
  code is UNKNOWN, never OFFLINE (master instruction section 4).
* ``orgstatus`` keeps the machine's original status. ``status`` can have been
  rewritten at ingest (ignore-alarms and idle-operation-time rules,
  MqttServerClass.cs ``ModifyStatus``), so for machines with ``ignorealarms``
  the stored ``status`` is not the raw controller state.
"""
from __future__ import annotations

from enum import Enum
from typing import Optional


class MachineState(str, Enum):
    WORKING = "WORKING"
    IDLE = "IDLE"
    ALARM = "ALARM"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


STATE_CODE_WORKING = "11"
STATE_CODE_IDLE = "12"
STATE_CODE_ALARM = "13"
STATE_CODE_OFFLINE = "B"
STATE_CODE_NA = "NA"

_CODE_TO_STATE = {
    STATE_CODE_WORKING: MachineState.WORKING,
    STATE_CODE_IDLE: MachineState.IDLE,
    STATE_CODE_ALARM: MachineState.ALARM,
    STATE_CODE_OFFLINE: MachineState.OFFLINE,
}


def map_status_code(code: Optional[object]) -> MachineState:
    """Map a stored FactoryDB status code to a :class:`MachineState`.

    ``None``, empty, 'NA' and any unrecognised value map to UNKNOWN.
    """
    if code is None:
        return MachineState.UNKNOWN
    text = str(code).strip()
    return _CODE_TO_STATE.get(text, MachineState.UNKNOWN)
