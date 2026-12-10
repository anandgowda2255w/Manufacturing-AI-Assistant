from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional


class APIResponse(BaseModel):
    status: str
    message: str
    data: Any


class HealthResponse(BaseModel):
    message: str


class ResultWindow(BaseModel):
    start: Optional[str] = None
    end: Optional[str] = None


class ManufacturingResultResponse(BaseModel):
    """Stable envelope around feature-specific deterministic FactoryDB payloads."""
    status: str
    reason_code: Optional[str] = None
    message: str = ""
    data_class: str
    is_final: bool
    source: Optional[str] = None
    window: ResultWindow
    warnings: List[str] = Field(default_factory=list)
    data: Optional[Dict[str, Any]] = None
