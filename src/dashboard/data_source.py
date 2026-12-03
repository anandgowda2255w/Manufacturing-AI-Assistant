"""Which kind of machine data this deployment shows, from configuration (never guessed from the data).

``COSMOS_DATA_SOURCE=simulated`` (or ``simulator``) on a deployment whose DigiFAC database is fed by the machine
simulator: every screen and every export then carries a "Simulated data" notice, so simulated values (e.g. "last
updated 2 seconds ago") are never mistaken for real live machines. Unset or any other value: real plant data.
"""
from __future__ import annotations

import os

_SIMULATED = {"simulated", "simulator", "simulation"}

SIMULATED_NOTICE = ("Simulated data: machine values come from the machine simulator, not from real machines.")


def is_simulated() -> bool:
    return os.environ.get("COSMOS_DATA_SOURCE", "").strip().casefold() in _SIMULATED


def data_source_label() -> str:
    return "Simulated data (machine simulator)" if is_simulated() else "Recorded plant data"
