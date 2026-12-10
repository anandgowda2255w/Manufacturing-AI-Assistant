from datetime import date
from fastapi import HTTPException

from backend.manufacturing_source import ManufacturingSourceUnavailable, get_service


def validate_date_range(start_date: date, end_date: date):
    if start_date > end_date:
        raise HTTPException(
            status_code=400,
            detail="Start date cannot be greater than end date"
        )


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
