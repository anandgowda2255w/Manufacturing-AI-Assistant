"""Numeric behaviour copied from FactoryDB's C# helpers.

Why a copy instead of Python's round(): .NET Core 3.1 ``Math.Round(double, digits)`` is implemented as
``Math.Round(value * 10^digits) / 10^digits`` (midpoint-to-even on the scaled double). That differs from
Python's ``round(x, 2)`` (which rounds the exact binary value) for inputs such as 1.115.

* ``Convert.ToInt64(double|decimal)``  -> round half to even (``to_int64``)
* ``Utility.ConvertToLong``            -> null/DBNull -> 0, any conversion failure -> 0
* ``Utility.GetDoubleValue(x, 2)``     -> "0" when NaN or 0, else ``Math.Round(x,2).ToString("0.00")``
"""
from __future__ import annotations

import math
from typing import Optional


def dotnet_round(value: float, digits: int = 2) -> float:
    """``Math.Round(double, digits)`` of .NET Core 3.1 (MidpointRounding.ToEven)."""
    if value is None or math.isnan(value) or math.isinf(value) or abs(value) >= 1e16:
        return value
    power = 10.0 ** digits
    return round(value * power) / power          # Python's round(float) is half-to-even on the double


def to_int64(value: float) -> int:
    """``Convert.ToInt64(double)``: half-to-even. Raises OverflowError for NaN/Infinity like .NET."""
    if value is None or math.isnan(value) or math.isinf(value):
        raise OverflowError("not representable as Int64")
    return int(round(value))


def convert_to_long(value) -> int:
    """``Utility.ConvertToLong``: null -> 0 and ANY failure -> 0 (MFGAI only uses this to document the rule;
    see oee.py for where MFGAI deliberately reports missing readings instead of 0)."""
    if value is None:
        return 0
    try:
        return to_int64(float(value))
    except (OverflowError, ValueError, TypeError):
        return 0


def get_double_value(value: Optional[float], digits: int = 2) -> str:
    """``Utility.GetDoubleValue``: the display string FactoryDB shows."""
    if value is None or (isinstance(value, float) and math.isnan(value)) or value == 0:
        return "0"
    r = dotnet_round(float(value), digits)
    return f"{r:.2f}" if digits == 2 else str(r)


def js_to_fixed2(x: float) -> float:
    """JavaScript ``Number.prototype.toFixed(2)``, which FactoryDB's UI uses for its 'Average OEE' banners
    (OeeUtilization.vue: ``(sumOee / n).toFixed(2)``): rounds the EXACT binary value, ties away from zero.
    So (0 + 73.27) / 2 = 36.635 (stored as 36.63499...) shows 36.63, where .NET Math.Round gives 36.64."""
    from decimal import ROUND_HALF_UP, Decimal
    if x is None or math.isnan(x) or math.isinf(x):
        return x
    return float(Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
