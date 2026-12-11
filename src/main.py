from branding import product_name
import os
from datetime import date
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from analytics.analytics_engine import (
    calculate_oee,
    get_oee_analytics,
    get_downtime_analytics,
    get_machine_downtime,
    get_rejection_analytics,
    get_machine_rejection,
    compare_machine_analytics,
    get_production_summary,
    get_machine_production_summary,
)

from backend.function_registry import (
    get_plant_production_summary,
)

from backend.models import APIResponse, HealthResponse

from backend.validators import (
    validate_date_range,
    validate_different_machines
)

from backend import security
from backend.rest_auth import authorize_machine, internal_error, plant_scope, require_principal
from backend.security import Principal
from backend.p2_routes import router as factory_data_p2_router

# AUTHENTICATION AND AUTHORIZATION (requirement U-12; details in backend/security.py)
# Every route below requires a trusted identity - a user bearer token (POST /auth/token) or the API key of a
# registered service account - and is authorized PER MACHINE on every request:
#   * the API key alone is not a master key: a service account reads only machines granted to it;
#   * an unauthorized machine and a non-existent machine give the same 404;
#   * plant-level answers cover only the caller's authorized machines;
#   * anything that cannot be verified is denied (fail-closed);
#   * every decision is audited (who, which machine, when, correlation id).

app = FastAPI(
    title=product_name(),
    description="Manufacturing analytics API over the plant's PostgreSQL machine database",
    version="3.0.0",
)
app.include_router(factory_data_p2_router)
protected = APIRouter(dependencies=[Depends(require_principal)])


@app.middleware("http")
async def _correlation_header(request: Request, call_next):
    response = await call_next(request)
    cid = getattr(request.state, "correlation_id", None)
    if cid:
        response.headers["X-Correlation-ID"] = cid
    return response


class TokenRequest(BaseModel):
    username: str
    password: str


@app.post("/auth/token", tags=["Authentication"], summary="Log in and obtain a short-lived bearer token")
def issue_token(body: TokenRequest, request: Request):
    """Verify credentials in factory PostgreSQL and issue a short-lived MFGAI bearer token."""
    from backend.auth import AuthenticationProviderUnavailable
    from backend.login_guard import LoginLocked, login
    cid = request.headers.get("X-Correlation-ID", "")
    cid = cid if security._CORRELATION_RE.match(cid or "") else security.uuid.uuid4().hex
    request.state.correlation_id = cid
    client = request.client.host if request.client else None
    try:
        user = login(body.username, body.password, channel="rest", client=client, correlation_id=cid)
    except LoginLocked as exc:
        raise HTTPException(status_code=429, detail=str(exc),
                            headers={"Retry-After": str(exc.retry_after)}) from None
    except AuthenticationProviderUnavailable:
        raise HTTPException(status_code=503, detail="FactoryDB authentication is temporarily unavailable.") from None
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    actor = f"user:{user['user_id']} ({user['username']})"
    try:
        token, ttl = security.issue_user_token(user["user_id"])
    except security.TokenConfigurationError:
        security.audit_access(actor, None, "denied", "rest", kind="authentication",
                              reason="user_tokens_not_configured", correlation_id=cid)
        raise HTTPException(status_code=503, detail="User authentication is not configured.")
    security.audit_access(actor, None, "allowed", "rest", kind="authentication", reason="token_issued",
                          correlation_id=cid)
    return {"access_token": token, "token_type": "bearer", "expires_in": ttl}


def success_response(message: str, result):
    """
    Build a single, flat API response.

    Analytics functions already return a {status, message, data} dict, so
    wrapping that whole dict inside another {status, message, data}
    envelope produced a doubly-nested response. Instead, take the actual
    payload out of "data" (if present) and return one flat object.
    """
    payload = result.get("data") if isinstance(result, dict) and "data" in result else result
    if isinstance(result, dict) and (result.get("status") == "partial" or result.get("state") == "PARTIAL"):
        # Partial coverage must never be presented as a complete result.
        return {"status": "partial", "message": result.get("message") or "The result is incomplete.",
                "data": payload}
    return {
        "status": "success",
        "message": message,
        "data": payload
    }


# Analytics error states -> HTTP status. UNAUTHORIZED uses the same uniform 404 as plant_scope so the
# REST API never reveals which machines exist; every other failure is an explicit error, never a 200.
_ERROR_STATE_HTTP = {"UNAVAILABLE": 503, "ERROR": 503, "TIMEOUT": 503, "INVALID_INPUT": 422,
                     "NO_DATA": 404, "UNAUTHORIZED": 404}


def validate_result(result, error_message):
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=error_message
        )

    # The FactoryDB database is unavailable: controlled 503 (no fallback data, no connection details).
    if isinstance(result, dict) and result.get("status") == "error" and result.get("state") == "UNAVAILABLE":
        raise HTTPException(
            status_code=503,
            detail=result.get("message") or "The FactoryDB data source is unavailable."
        )

    # Any other failed analytics result must not be wrapped as {"status": "success", "data": null}.
    if isinstance(result, dict) and result.get("status") in ("error", "no_data"):
        state = result.get("state") or ("NO_DATA" if result.get("status") == "no_data" else "ERROR")
        code = _ERROR_STATE_HTTP.get(state, 500)
        if state == "UNAUTHORIZED":
            raise HTTPException(status_code=code, detail="No data found")
        if state == "NO_DATA":
            raise HTTPException(status_code=code, detail=result.get("message") or error_message)
        raise HTTPException(status_code=code, detail=result.get("message") or "The analytics request failed.")

    return result


@protected.get(
    "/",
    response_model=HealthResponse,
    tags=["System"],
    summary="API Health Check"
)
def home():
    return {
        "message": "AI Manufacturing Assistant API is running successfully"
    }


@protected.get(
    "/oee",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Calculate Overall Equipment Effectiveness"
)
def oee(
    principal: Principal = Depends(require_principal),
    machine_id: str = Query(..., min_length=1),
    start_date: date = Query(...),
    end_date: date = Query(...)
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        machine_id = machine_id.strip().upper()

        machine_id = authorize_machine(principal, machine_id)

        result = calculate_oee(
            machine_id,
            str(start_date),
            str(end_date)
        )

        validate_result(
            result,
            "No OEE data found"
        )

        return success_response(
            "OEE calculated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("OEE calculation failed", e, principal)


@protected.get(
    "/oee/plant",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Calculate Plant-wide Overall Equipment Effectiveness"
)
def oee_plant(
    principal: Principal = Depends(require_principal),
    start_date: date = Query(...),
    end_date: date = Query(...)
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        result = get_oee_analytics(
            str(start_date),
            str(end_date),
            machine_ids=plant_scope(principal)
        )

        validate_result(
            result,
            "No OEE data found"
        )

        return success_response(
            "Plant-wide OEE calculated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Plant-wide OEE calculation failed", e, principal)


@protected.get(
    "/downtime",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Get Machine Downtime Analytics"
)
def downtime(
    principal: Principal = Depends(require_principal),
    start_date: date = Query(...),
    end_date: date = Query(...)
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        result = get_downtime_analytics(
            str(start_date),
            str(end_date),
            machine_ids=plant_scope(principal)
        )

        validate_result(
            result,
            "No downtime data found"
        )

        return success_response(
            "Downtime analytics generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Downtime analytics failed", e, principal)


@protected.get(
    "/rejection",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Get Rejection Analytics"
)
def rejection(
    principal: Principal = Depends(require_principal),
    start_date: date = Query(...),
    end_date: date = Query(...)
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        result = get_rejection_analytics(
            str(start_date),
            str(end_date),
            machine_ids=plant_scope(principal)
        )

        validate_result(
            result,
            "No rejection data found"
        )

        return success_response(
            "Rejection analytics generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Rejection analytics failed", e, principal)


@protected.get(
    "/compare",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Compare Machine Performance"
)
def compare(
    principal: Principal = Depends(require_principal),
    machine1: str = Query(
        ...,
        min_length=1,
        description="First Machine ID"
    ),
    machine2: str = Query(
        ...,
        min_length=1,
        description="Second Machine ID"
    ),
    start_date: date = Query(
        ...,
        description="Start Date (YYYY-MM-DD)"
    ),
    end_date: date = Query(
        ...,
        description="End Date (YYYY-MM-DD)"
    )
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        machine1 = machine1.strip().upper()
        machine2 = machine2.strip().upper()

        validate_different_machines(
            machine1,
            machine2
        )

        machine1 = authorize_machine(principal, machine1)

        machine2 = authorize_machine(principal, machine2)

        result = compare_machine_analytics(
            machine_ids=[machine1, machine2],
            start_date=str(start_date),
            end_date=str(end_date),
            user_id=str(principal.id),
        )

        validate_result(
            result,
            "No comparison data found"
        )

        return success_response(
            "Machine comparison completed successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Machine comparison failed", e, principal)

@protected.get(
    "/production-summary",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Generate Production Summary Report"
)
def production_summary(
    principal: Principal = Depends(require_principal),
    start_date: date | None = Query(None, description="Start Date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="End Date (YYYY-MM-DD)")
):

    try:

        if start_date is not None and end_date is not None:
            validate_date_range(
                start_date,
                end_date
            )

        result = get_production_summary(
            str(start_date) if start_date is not None else None,
            str(end_date) if end_date is not None else None,
            machine_ids=plant_scope(principal),
            user_id=str(principal.id),          # S4-02: the production-screen calculator authorizes by identity
        )

        validate_result(
            result,
            "No production data found"
        )

        return success_response(
            "Production summary generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Production summary failed", e, principal)

    finally:
        pass


@protected.get(
    "/production-summary/plant",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Generate Plant-wide Production Summary Report"
)
def production_summary_plant(
    principal: Principal = Depends(require_principal),
    start_date: date | None = Query(None, description="Start Date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="End Date (YYYY-MM-DD)")
):

    try:

        if start_date is not None and end_date is not None:
            validate_date_range(
                start_date,
                end_date
            )

        result = get_plant_production_summary(
            str(start_date) if start_date is not None else None,
            str(end_date) if end_date is not None else None,
            machine_ids=plant_scope(principal),
            user_id=str(principal.id),
        )

        validate_result(
            result,
            "No production data found"
        )

        return success_response(
            "Plant-wide production summary generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Plant-wide production summary failed", e, principal)

    finally:
        pass


@protected.get(
    "/downtime/machine",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Get Machine-specific Downtime Analytics"
)
def downtime_machine(
    principal: Principal = Depends(require_principal),
    machine_id: str = Query(..., min_length=1, description="Machine ID"),
    start_date: date = Query(..., description="Start Date (YYYY-MM-DD)"),
    end_date: date = Query(..., description="End Date (YYYY-MM-DD)")
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        machine_id = machine_id.strip().upper()

        machine_id = authorize_machine(principal, machine_id)

        result = get_machine_downtime(
            machine_id,
            str(start_date),
            str(end_date)
        )

        validate_result(
            result,
            "No downtime data found"
        )

        return success_response(
            "Machine downtime analytics generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Machine downtime analytics failed", e, principal)


@protected.get(
    "/rejection/machine",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Get Machine-specific Rejection Analytics"
)
def rejection_machine(
    principal: Principal = Depends(require_principal),
    machine_id: str = Query(..., min_length=1, description="Machine ID"),
    start_date: date = Query(..., description="Start Date (YYYY-MM-DD)"),
    end_date: date = Query(..., description="End Date (YYYY-MM-DD)")
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        machine_id = machine_id.strip().upper()

        machine_id = authorize_machine(principal, machine_id)

        result = get_machine_rejection(
            machine_id,
            str(start_date),
            str(end_date)
        )

        validate_result(
            result,
            "No rejection data found"
        )

        return success_response(
            "Machine rejection analytics generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Machine rejection analytics failed", e, principal)


@protected.get(
    "/production-summary/machine",
    response_model=APIResponse,
    tags=["Analytics"],
    summary="Generate Machine-specific Production Summary Report"
)
def production_summary_machine(
    principal: Principal = Depends(require_principal),
    machine_id: str = Query(..., min_length=1, description="Machine ID"),
    start_date: date = Query(..., description="Start Date (YYYY-MM-DD)"),
    end_date: date = Query(..., description="End Date (YYYY-MM-DD)")
):
    try:

        validate_date_range(
            start_date,
            end_date
        )

        machine_id = machine_id.strip().upper()

        machine_id = authorize_machine(principal, machine_id)

        result = get_machine_production_summary(
            machine_id,
            str(start_date),
            str(end_date),
            user_id=str(principal.id),
        )

        validate_result(
            result,
            "No production data found"
        )

        return success_response(
            "Machine production summary generated successfully",
            result
        )

    except HTTPException:
        raise

    except Exception as e:
        raise internal_error("Machine production summary failed", e, principal)


app.include_router(protected)
