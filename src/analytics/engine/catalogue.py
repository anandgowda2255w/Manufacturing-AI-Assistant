"""What data exists: the history date range (plant and per machine) and the configured machines.

Moved verbatim from analytics/analytics_engine.py, which re-exports every name; its docstring states the
rules shared by all entry points.
"""
from __future__ import annotations

from backend.manufacturing_source import ManufacturingSourceUnavailable
from analytics.engine._common import get_service


# catalogue
def get_db_date_range():
    """Earliest and latest date with machine history in FactoryDB. Raises ManufacturingSourceUnavailable
    when the source cannot be used; ``None`` dates mean the history table is empty."""
    rng = get_service().repo.history_date_range()
    if not rng:
        return {"min_date": None, "max_date": None}
    return {"min_date": rng["min"].date().isoformat(), "max_date": rng["max"].date().isoformat()}


def get_machine_db_date_range(machine_id):
    """One machine's own history bounds (never the fleet envelope).

    ``min_date``/``max_date`` are None when coverage cannot be established; then ``reason_code`` and
    ``message`` give the actual technical reason (unknown machine, unsupported history type, no rows,
    or the sanitised database failure). A failed read is reported as a failure, never as "no history".
    """
    try:
        repo = get_service().repo
        bounds = (repo.machine_history_bounds(machine_id) if hasattr(repo, "machine_history_bounds")
                  else None)
        if bounds is None:
            rng = repo.machine_history_date_range(machine_id)
            bounds = ({"status": "OK", "min": rng["min"], "max": rng["max"], "source": rng.get("source")}
                      if rng else {"status": "NO_ROWS", "source": None,
                                   "message": "No history rows exist for this machine."})
    except ManufacturingSourceUnavailable as exc:
        return {"min_date": None, "max_date": None, "source": None, "reason_code": exc.category,
                "message": f"Historical coverage could not be read: {exc.public_message}"}
    if bounds["status"] != "OK":
        return {"min_date": None, "max_date": None, "source": bounds.get("source"),
                "reason_code": bounds["status"], "message": bounds.get("message")}
    return {"min_date": bounds["min"].date().isoformat(), "max_date": bounds["max"].date().isoformat(),
            "source": bounds.get("source"), "machine_id": bounds.get("machine_id")}


def get_all_machines():
    """Machines configured in FactoryDB (``devicesettings``). Raises ManufacturingSourceUnavailable."""
    return [{"machine_id": m.machine_id, "machine_name": m.machine_name}
            for m in get_service().repo.list_machines()]
