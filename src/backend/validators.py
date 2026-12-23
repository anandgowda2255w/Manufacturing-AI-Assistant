import os
from datetime import date
from fastapi import HTTPException

from backend.manufacturing_source import ManufacturingSourceUnavailable, get_service


def max_range_days() -> int:
    """Longest period one REST request may ask for (MFGAI_MAX_REST_RANGE_DAYS, default 366)."""
    try:
        return max(1, int(os.environ.get("MFGAI_MAX_REST_RANGE_DAYS", 366)))
    except ValueError:
        return 366


def validate_date_range(start_date: date, end_date: date):
    if start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="Start date cannot be greater than end date"
        )
    if (end_date - start_date).days + 1 > max_range_days():
        raise HTTPException(status_code=400, detail=f"Ask for at most {max_range_days()} days at a time.")


def validate_machine_exists(machine_id: str):
    """Check the machine against FactoryDB ``devicesettings`` (case-insensitive id match).
    A FactoryDB outage is a controlled 503, never a silent pass."""
    try:
        machines = get_service().repo.list_machines()
    except ManufacturingSourceUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.message) from None
    for m in machines:
        if m.machine_id.upper() == str(machine_id).upper():
            return m.machine_id
    raise HTTPException(status_code=404, detail=f"Machine '{machine_id}' not found")


def validate_different_machines(machine1: str, machine2: str):
    if machine1.upper() == machine2.upper():
        raise HTTPException(
            status_code=400,
            detail="Please select two different machines"
        )
