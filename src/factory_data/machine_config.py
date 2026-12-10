"""Per-machine configuration (FactoryDB ``devicesettings``).

Fields mirror ``DBConnection.GetDeviceDetails`` (FactoryDB).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MachineConfig:
    machine_id: str
    machine_name: str
    group_id: int
    brand_id: int
    history_type: int          # 1 = daily views (machinerealtimehistory), 2 = machinerawdata
    time_calculation_type: int  # 1, 2 or 3 - selects PT/CT/OT rule
    ignore_alarms: bool
    pwr_max: int
    opr_max: int
    cut_max: int
    dt_classification_type: int = 0
    enabled: bool = True


DEVICE_SETTINGS_SQL = (
    "SELECT machineid, machinename, groupid, brandid, historytype, "
    "timecalculationtype, ignorealarms, pwrmax, oprmax, cutmax, dtclasscalc, enable1 "
    "FROM devicesettings"
)
