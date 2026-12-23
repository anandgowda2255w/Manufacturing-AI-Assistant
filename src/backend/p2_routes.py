"""FastAPI routes over the deterministic FactoryDB P2 service facade.

Routes contain request validation and authorization only; all calculations
remain in ``factory_data.service.ManufacturingService``.
"""
from datetime import date, datetime, time, timedelta
import logging
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.manufacturing_source import ManufacturingSourceUnavailable, get_service
from backend.models import ManufacturingResultResponse
from backend.validators import max_range_days
from backend.rest_auth import authorize_machine, plant_scope
from backend.security import Principal
from backend.rest_auth import require_principal
from factory_data.window import TimeWindow

router = APIRouter(prefix="/v1/factory", tags=["FactoryDB P2"], dependencies=[Depends(require_principal)])
_log = logging.getLogger("mfgai.p2_api")


class FeatureRequest(BaseModel):
    machine_ids: List[str] = Field(default_factory=list, max_length=250)
    all_machines: bool = False
    start_date: date
    end_date: date


class ShiftRequest(BaseModel):
    machine_id: str = Field(min_length=1, max_length=128)
    day: date
    metrics: List[str] = Field(default_factory=lambda: ["production"], min_length=1, max_length=8)


class OrderRequest(BaseModel):
    order: Optional[str] = Field(default=None, max_length=128)
    machine_id: Optional[str] = Field(default=None, max_length=128)
    status: Optional[int] = Field(default=None, ge=0, le=4)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    date_basis: Optional[Literal["planned_date", "execution_start", "execution_finish", "order_created"]] = None
    limit: int = Field(default=50, ge=1, le=500)


class ProductionOutputRequest(BaseModel):
    machine_ids: List[str] = Field(default_factory=list, max_length=250)
    all_machines: bool = False
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    date_basis: Optional[Literal["planned_date", "execution_start", "execution_finish"]] = None
    status: Optional[int] = Field(default=None, ge=0, le=4)
    limit: int = Field(default=100, ge=1, le=500)


def _period(start: date, end: date) -> TimeWindow:
    if end < start:
        raise HTTPException(status_code=422, detail="end_date must be on or after start_date.")
    if (end - start).days + 1 > max_range_days():
        raise HTTPException(status_code=422, detail=f"Ask for at most {max_range_days()} days at a time.")
    # Public dates are inclusive; FactoryDB windows use an exclusive end.
    return TimeWindow(datetime.combine(start, time.min), datetime.combine(end + timedelta(days=1), time.min))


def _authorize_many(principal: Principal, body: FeatureRequest):
    if body.all_machines:
        scope = plant_scope(principal, "rest")
        if scope is None:
            raise HTTPException(status_code=404, detail="No data found")
        return list(scope)
    if not body.machine_ids:
        raise HTTPException(status_code=422, detail="Provide machine_ids or set all_machines=true.")
    return [authorize_machine(principal, machine_id) for machine_id in dict.fromkeys(body.machine_ids)]


def _safe_call(fn):
    try:
        result = fn()
        return result.to_dict()
    except ManufacturingSourceUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.message) from None
    except HTTPException:
        raise
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        _log.error("FactoryDB request failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="FactoryDB request could not be completed.") from None


def _feature(body: FeatureRequest, principal: Principal, method: str, **kwargs):
    mids = _authorize_many(principal, body)
    win = _period(body.start_date, body.end_date)
    # The authorized scope is always passed explicitly. Letting the service
    # expand all_machines=True here would discard that scope and leak rows.
    return _safe_call(lambda: getattr(get_service(), method)(mids, win, all_machines=False, **kwargs))


@router.get("/machine-status/{machine_id}", response_model=ManufacturingResultResponse)
def machine_status(machine_id: str, mode: str = Query(default="current", pattern="^(current|historical)$"),
                   at: Optional[datetime] = None, start_date: Optional[date] = None,
                   end_date: Optional[date] = None, principal: Principal = Depends(require_principal)):
    mid = authorize_machine(principal, machine_id)
    window = _period(start_date, end_date) if start_date and end_date else None
    if bool(start_date) != bool(end_date):
        raise HTTPException(status_code=422, detail="Provide both start_date and end_date.")
    if mode == "historical" and at is None and window is None:
        raise HTTPException(status_code=422, detail="Historical status requires at or a complete date range.")
    return _safe_call(lambda: get_service().machine_status(mid, mode=mode, at=at, window=window))


@router.post("/production", response_model=ManufacturingResultResponse)
def production(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "production")


@router.post("/oee", response_model=ManufacturingResultResponse)
def oee(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "oee")


@router.post("/utilisation", response_model=ManufacturingResultResponse)
def utilisation(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "utilisation")


@router.post("/downtime", response_model=ManufacturingResultResponse)
def downtime(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "downtime")


@router.post("/shift-comparison", response_model=ManufacturingResultResponse)
def shift_comparison(body: ShiftRequest, principal: Principal = Depends(require_principal)):
    mid = authorize_machine(principal, body.machine_id)
    return _safe_call(lambda: get_service().shift_comparison(mid, body.day, metrics=body.metrics))


@router.post("/setup-time", response_model=ManufacturingResultResponse)
def setup_time(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "setup_time")


@router.post("/alarm-history", response_model=ManufacturingResultResponse)
def alarm_history(body: FeatureRequest, include_ignored: bool = False,
                  principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "alarm_history", include_ignored=include_ignored)


@router.post("/rejections", response_model=ManufacturingResultResponse)
def rejections(body: FeatureRequest, principal: Principal = Depends(require_principal)):
    return _feature(body, principal, "rejections")


@router.post("/production-orders", response_model=ManufacturingResultResponse)
def production_orders(body: OrderRequest, principal: Principal = Depends(require_principal)):
    if body.machine_id is None:
        raise HTTPException(status_code=422, detail="machine_id is required for an authorized order lookup.")
    mid = authorize_machine(principal, body.machine_id)
    if bool(body.start_date) != bool(body.end_date):
        raise HTTPException(status_code=422, detail="Provide both start_date and end_date.")
    if body.start_date and body.date_basis is None:
        raise HTTPException(status_code=422, detail="Choose date_basis: planned_date, execution_start, or execution_finish.")
    if body.start_date:
        _period(body.start_date, body.end_date)      # the same order and length rules as every other route
    if body.date_basis == "order_created":
        raise HTTPException(status_code=422,
                            detail="FactoryDB does not expose a verified ERP order-creation date; import/closure times cannot substitute.")
    if body.date_basis and not body.start_date:
        raise HTTPException(status_code=422, detail="date_basis requires both start_date and end_date.")
    return _safe_call(lambda: get_service().production_orders(order=body.order, machine_id=mid,
                                                              status=body.status,
                                                              start_date=body.start_date.isoformat() if body.start_date else None,
                                                              end_date=body.end_date.isoformat() if body.end_date else None,
                                                              date_basis=body.date_basis, limit=body.limit))


@router.post("/production-output", response_model=ManufacturingResultResponse)
def production_output(body: ProductionOutputRequest, principal: Principal = Depends(require_principal)):
    if body.all_machines:
        scope = plant_scope(principal, "rest")
        if not scope:
            raise HTTPException(status_code=404, detail="No authorized machines are available.")
        mids = list(scope)
    else:
        if not body.machine_ids:
            raise HTTPException(status_code=422, detail="Provide machine_ids or set all_machines=true.")
        mids = [authorize_machine(principal, mid) for mid in dict.fromkeys(body.machine_ids)]
    if bool(body.start_date) != bool(body.end_date):
        raise HTTPException(status_code=422, detail="Provide both start_date and end_date.")
    if body.start_date and body.date_basis is None:
        raise HTTPException(status_code=422, detail="Choose date_basis: planned_date, execution_start, or execution_finish.")
    if body.start_date:
        _period(body.start_date, body.end_date)      # the same order and length rules as every other route
    return _safe_call(lambda: get_service().production_output(
        machine_ids=mids, start_date=body.start_date.isoformat() if body.start_date else None,
        end_date=body.end_date.isoformat() if body.end_date else None, date_basis=body.date_basis,
        status=body.status, limit=body.limit))
