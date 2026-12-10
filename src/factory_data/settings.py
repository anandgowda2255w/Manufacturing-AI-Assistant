"""Site-level FactoryDB settings that change calculation results (U-14).

Each field maps to a verified FactoryDB setting (MiscSettings.cs):

=====================  ============================================================  ===========  =====================
field                  FactoryDB column                                                required     valid values
=====================  ============================================================  ===========  =====================
frequency_seconds      mqttserversettings.frequencyinseconds                         yes          integer >= 1
frequency_seconds_raw  devicerawdatasettings.frequencyinseconds                      only for     integer >= 1
                                                                                     raw-data
                                                                                     (type 2) machines
max_diff_part_count    othersettings.maxdiffpartcount                                yes          integer >= 1
oee_perf_calc          scriptsettings.oeeperfcalc                                    yes          integer >= 0 (FactoryDB
                                                                                                  tests ``== 1``; other
                                                                                                  values behave alike)
default_msg_seconds    scriptsettings.defaultmsginseconds                            no (only     integer >= 1
                                                                                     freshness)
=====================  ============================================================  ===========  =====================

There are NO fallbacks: a missing required setting, or an invalid value, is an explicit configuration error that names
the setting. (Previously ``oeeperfcalc`` defaulted to 0 and the raw frequency to the history frequency; both guesses
are removed.) Freshness limits (``stale_after_seconds`` / ``stale_multiplier``) are MFGAI configuration, not FactoryDB
settings.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Dict, Optional

from .errors import SourceInvalidConfiguration


_LABEL = {
    "frequency_seconds": "FactoryDB setting mqttserversettings.frequencyinseconds",
    "max_diff_part_count": "FactoryDB setting othersettings.maxdiffpartcount",
    "oee_perf_calc": "FactoryDB setting scriptsettings.oeeperfcalc",
    "frequency_seconds_raw": "FactoryDB setting devicerawdatasettings.frequencyinseconds",
    "default_msg_seconds": "FactoryDB setting scriptsettings.defaultmsginseconds",
}


@dataclass(frozen=True)
class FactorySettings:
    frequency_seconds: int
    max_diff_part_count: int
    oee_perf_calc: Optional[int] = None
    frequency_seconds_raw: Optional[int] = None
    default_msg_seconds: Optional[int] = None
    stale_multiplier: float = 3.0
    stale_after_seconds: Optional[int] = None

    def validate(self) -> None:
        _check_int(_LABEL["frequency_seconds"], self.frequency_seconds, 1, required=True)
        _check_int(_LABEL["max_diff_part_count"], self.max_diff_part_count, 1, required=True)
        _check_int(_LABEL["oee_perf_calc"], self.oee_perf_calc, 0, required=False)
        _check_int(_LABEL["frequency_seconds_raw"], self.frequency_seconds_raw, 1, required=False)
        _check_int(_LABEL["default_msg_seconds"], self.default_msg_seconds, 1, required=False)

    def require_oee_perf_calc(self) -> int:
        if self.oee_perf_calc is None:
            raise SourceInvalidConfiguration("FactoryDB setting scriptsettings.oeeperfcalc is not populated; OEE cannot "
                                             "be calculated without guessing it.")
        return self.oee_perf_calc

    def require_raw_frequency(self) -> int:
        if self.frequency_seconds_raw is None:
            raise SourceInvalidConfiguration("FactoryDB setting devicerawdatasettings.frequencyinseconds is not populated; "
                                             "raw-data (history type 2) machines cannot be calculated without it.")
        return self.frequency_seconds_raw

    def effective_stale_after_seconds(self) -> Optional[int]:
        """Seconds after which the newest history row means 'not current' (None = cannot be established)."""
        if self.stale_after_seconds is not None:
            return int(self.stale_after_seconds)
        if self.default_msg_seconds:
            return int(self.default_msg_seconds * self.stale_multiplier)
        return None

    def as_audit_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def _check_int(label: str, value: Any, lo: int, *, required: bool) -> None:
    if value is None:
        if required:
            raise SourceInvalidConfiguration(f"{label} is not populated.")
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise SourceInvalidConfiguration(f"{label} must be a whole number (got {type(value).__name__}).")
    if value < lo:
        raise SourceInvalidConfiguration(f"{label} must be at least {lo} (got {value}).")


def _to_int(label: str, v: Any) -> Optional[int]:
    if v is None:
        return None
    try:
        if isinstance(v, float) and not v.is_integer():
            raise ValueError
        return int(v)
    except (TypeError, ValueError):
        raise SourceInvalidConfiguration(f"{label} is not a whole number.") from None


def parse_settings(freq, freq_raw, max_diff, perf, default_msg, *, stale_after_seconds: Optional[int] = None,
                   stale_multiplier: float = 3.0) -> FactorySettings:
    """Build validated settings from raw column values (None = NULL / no row)."""
    s = FactorySettings(
        _to_int("FactoryDB setting mqttserversettings.frequencyinseconds", freq),
        _to_int("FactoryDB setting othersettings.maxdiffpartcount", max_diff),
        _to_int("FactoryDB setting scriptsettings.oeeperfcalc", perf),
        _to_int("FactoryDB setting devicerawdatasettings.frequencyinseconds", freq_raw),
        _to_int("FactoryDB setting scriptsettings.defaultmsginseconds", default_msg),
        stale_multiplier, stale_after_seconds)
    if s.frequency_seconds is None:
        raise SourceInvalidConfiguration("FactoryDB setting mqttserversettings.frequencyinseconds is not populated.")
    if s.max_diff_part_count is None:
        raise SourceInvalidConfiguration("FactoryDB setting othersettings.maxdiffpartcount is not populated.")
    s.validate()
    s.require_oee_perf_calc()
    return s


SETTINGS_SQL = (
    ("freq", "SELECT frequencyinseconds FROM mqttserversettings LIMIT 1"),
    ("freq_raw", "SELECT frequencyinseconds FROM devicerawdatasettings LIMIT 1"),
    ("max_diff", "SELECT maxdiffpartcount FROM othersettings LIMIT 1"),
    ("script", "SELECT oeeperfcalc, defaultmsginseconds FROM scriptsettings LIMIT 1"),
)


def read_settings(query, *, stale_after_seconds: Optional[int] = None, stale_multiplier: float = 3.0) -> FactorySettings:
    """``query(sql) -> list of rows``. Used both at start-up and for every refresh."""
    first = lambda rows: rows[0][0] if rows else None
    freq = first(query(SETTINGS_SQL[0][1]))
    freq_raw = first(query(SETTINGS_SQL[1][1]))
    max_diff = first(query(SETTINGS_SQL[2][1]))
    row = (query(SETTINGS_SQL[3][1]) or [(None, None)])[0]
    return parse_settings(freq, freq_raw, max_diff, row[0], row[1], stale_after_seconds=stale_after_seconds,
                          stale_multiplier=stale_multiplier)


def load_settings(conn, *, stale_after_seconds: Optional[int] = None, stale_multiplier: float = 3.0) -> FactorySettings:
    """Read the settings through an open connection (start-up path)."""
    def query(sql):
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()
    return read_settings(query, stale_after_seconds=stale_after_seconds, stale_multiplier=stale_multiplier)
