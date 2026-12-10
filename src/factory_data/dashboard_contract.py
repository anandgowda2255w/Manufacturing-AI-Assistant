"""The FactoryDB Dashboard API response contract (field level).

Source of truth: ``FactoryWebAPI/Controllers/DashboardController.cs``
(``GET api/Dashboard?Parm=<userid>`` and ``GET api/Dashboard/Machine?machine=<id>&UserId=<id>``).

What is VERIFIED from the supplied FactoryDB code
-----------------------------------------------
* The body is NOT a ``{status, data, message}`` envelope. The controller returns
  ``new JsonResult(DataTable)``; with the API's Newtonsoft configuration
  (Startup.cs: ``AddNewtonsoftJson`` + ``DefaultContractResolver``, no camel-casing) a DataTable
  is written as a JSON ARRAY OF ROW OBJECTS keyed by the SQL column names.
* The row columns are exactly the 26 below, in this order (the ``mreal`` CTE column list plus
  ``commondowntimename``).
* ``commondtduration`` and ``statusduration`` are cast ``::text`` in SQL.
* ``commondowntimename`` = downtimesettings.downtimename for ``commondtcode`` or the literal
  ``'Others(999)'`` when there is no match (RIGHT JOIN + COALESCE).
* Only machines with ``devicesettings.enable1 = true`` that also have a row in groupsettings,
  categorysettings, inchargesettings and machinebrandsettings (INNER joins) and a row in
  ``machinerealtime`` appear. An unknown, disabled or not-permitted machine yields ``[]`` (HTTP 200).
* Errors are returned as HTTP 400 with a JSON string (the exception message).

What is supported only by the UI sample (Factory_UI/src/shared/constants.js ``dashboardMachineList``)
-------------------------------------------------------------------------------------------------
That static sample row shows JSON value types and formats: text for numeric-looking columns
(``"900"``, ``"0"``), durations as ``H+:MM:SS`` (e.g. ``"771:57:44"``), ``seldowntimetype`` as a
number, status ``"12"``, alarm code ``"-1"``. It is a UI fixture, not a captured API response, and it
omits five columns (categoryname, inchargename, machinetype, spinldethreshold, feedthreshold).

NOT VERIFIED (missing from the supplied files; needs a real captured response or the DDL)
-----------------------------------------------------------------------------------------
* JSON types of the five columns absent from the sample, and of ``alarmduration`` (not cast to
  text in SQL; a TimeSpan would serialise as ``d.hh:mm:ss``).
* Any real value for ``commondtcode`` / ``commondtduration`` / ``seldowntimetype`` while running.
* That the deployed API version returns exactly this shape.
Therefore MFGAI's status rows are "contract-shaped" but are NOT labelled API-compatible until a real
Dashboard API response has been compared.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

DASHBOARD_COLUMNS = (
    "groupname", "categoryname", "inchargename", "machineid", "machinename", "brandname",
    "machinetype", "spinldethreshold", "feedthreshold", "status", "commondtcode",
    "commondtduration", "seldowntimetype", "statusduration", "alarmcode", "alarmduration",
    "spindlespeed", "actualfeedrate", "currentpartcount", "targetpartcount", "mainprogramname",
    "spindleoverride", "feedoverride", "productid", "operatorid", "commondowntimename",
)

#: columns present in the UI sample row (value types therefore evidenced)
IN_UI_SAMPLE = frozenset({
    "groupname", "machineid", "machinename", "brandname", "status", "commondtcode",
    "commondtduration", "seldowntimetype", "statusduration", "alarmcode", "alarmduration",
    "spindlespeed", "actualfeedrate", "currentpartcount", "targetpartcount", "mainprogramname",
    "spindleoverride", "feedoverride", "productid", "operatorid", "commondowntimename"})
SQL_ONLY = frozenset(DASHBOARD_COLUMNS) - IN_UI_SAMPLE

DURATION_COLUMNS = ("commondtduration", "statusduration", "alarmduration")
_DURATION = re.compile(r"^\d+:[0-5]\d:[0-5]\d$")
#: sample-evidenced JSON types
_STR_COLUMNS = ("groupname", "machineid", "machinename", "brandname", "status", "commondtcode",
                "alarmcode", "spindlespeed", "actualfeedrate", "currentpartcount",
                "targetpartcount", "mainprogramname", "spindleoverride", "feedoverride",
                "productid", "operatorid", "commondowntimename") + DURATION_COLUMNS


def duration_to_seconds(text: Any) -> Optional[int]:
    """'771:57:44' -> seconds. Returns None for anything that is not H+:MM:SS."""
    if not isinstance(text, str) or not _DURATION.match(text):
        return None
    h, m, s = (int(x) for x in text.split(":"))
    return h * 3600 + m * 60 + s


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def normalize_value(v: Any) -> Any:
    """Make a database value JSON-compatible the way a Newtonsoft DataTable would."""
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, timedelta):
        return format_duration(int(v.total_seconds()))
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def validate_row(row: Dict[str, Any]) -> List[str]:
    """Contract problems of one row (empty list = conforms to what is evidenced)."""
    problems: List[str] = []
    keys = list(row.keys())
    if keys != list(DASHBOARD_COLUMNS):
        missing = [c for c in DASHBOARD_COLUMNS if c not in row]
        extra = [k for k in keys if k not in DASHBOARD_COLUMNS]
        if missing:
            problems.append(f"missing columns: {missing}")
        if extra:
            problems.append(f"unexpected columns: {extra}")
        if not missing and not extra:
            problems.append("column order differs from the FactoryDB query")
    for c in _STR_COLUMNS:
        if c in row and row[c] is not None and not isinstance(row[c], str):
            problems.append(f"{c} should be a string (UI sample), got {type(row[c]).__name__}")
    for c in DURATION_COLUMNS:
        v = row.get(c)
        if isinstance(v, str) and not _DURATION.match(v):
            problems.append(f"{c} is not H+:MM:SS: {v!r}")
    v = row.get("seldowntimetype")
    if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
        problems.append("seldowntimetype should be a number (UI sample)")
    return problems


#: Port of DashboardController.GetDashboardMachineDetails WITHOUT the per-user machine scoping
#: (FactoryDB scopes through usermanager via a client-supplied user id; MFGAI applies its own
#: authorization in P3). ``{machine_filter}`` is either empty or ``AND mr.machineid = %s``.
DASHBOARD_SQL = """
WITH ids_to_match AS (SELECT dt.downtimecode, dt.downtimename AS dtn FROM downtimesettings dt),
mreal AS (
  SELECT gs.groupname, cs.categoryname, ic.inchargename, mr.machineid, ds.machinename, bs.brandname,
         ds.machinetype, ds.spinldethreshold, ds.feedthreshold, mr.status,
         mr.commondowntime AS commondtcode, mr.commondowntimeduration::text AS commondtduration,
         mr.seldowntimetype, mr.statusduration::text AS statusduration, mr.alarmcode,
         mr.alarmduration, mr.spindlespeed, mr.actualfeedrate, mr.currentpartcount,
         mr.targetpartcount, mr.mainprogramname, mr.spindleoverride, mr.feedoverride,
         mr.productid, mr.operatorid
  FROM machinerealtime mr, devicesettings ds, groupsettings gs, machinebrandsettings bs,
       categorysettings cs, inchargesettings ic
  WHERE mr.machineid = ds.machineid AND ds.groupid = gs.groupid AND ds.categoryid = cs.categoryid
    AND ds.inchargeid = ic.inchargeid AND ds.brandid = bs.brandid AND ds.enable1 = true
    {machine_filter})
SELECT mr.*, COALESCE(dtn, 'Others(999)') AS commondowntimename
FROM ids_to_match i RIGHT JOIN mreal mr ON (mr.commondtcode = i.downtimecode)
ORDER BY mr.machineid
"""
