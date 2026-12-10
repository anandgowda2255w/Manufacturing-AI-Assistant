import inspect
import logging
import traceback

from backend.function_registry import FUNCTION_REGISTRY

logger = logging.getLogger(__name__)


def _accepted_params(function):
    """Keyword names the function accepts, or None when it takes **kwargs / cannot be inspected."""
    try:
        params = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return None
    if any(p.kind == p.VAR_KEYWORD for p in params):
        return None
    return {p.name for p in params}


def execute_tool(function_name, arguments, user_id=None):
    """Execute a registered function with the given arguments. Returns structured result."""
    if function_name not in FUNCTION_REGISTRY:
        return {
            "status": "error",
            "message": "Invalid machine selected or unknown analysis type. Please try again."
        }
    try:
        # Filter out null/None arguments so functions use defaults
        clean_args = {k: v for k, v in arguments.items() if v is not None}
        # Display-only tags (e.g. requested_metric) are not backend parameters; every caller path
        # (single, multi-tool, follow-up) is filtered here against the function's real signature.
        accepted = _accepted_params(FUNCTION_REGISTRY[function_name])
        if accepted is not None:
            clean_args = {k: v for k, v in clean_args.items() if k in accepted}
        if function_name in {"get_production_summary", "get_plant_production_summary", "get_machine_production_summary",
                             "get_machine_setup_time", "get_production_order_progress", "get_production_output",
                             "compare_machine_analytics", "rank_machines_by_metric", "get_metric_trend", "get_data_coverage",
                             "get_shift_analytics", "get_alarm_analytics", "get_plant_setup_time",
                             "get_status_history", "get_part_wise_oee", "get_operator_wise_oee",
                             "get_work_order_production"}:
            clean_args["user_id"] = user_id
        function = FUNCTION_REGISTRY[function_name]
        from factory_data.postgres_repository import query_profile
        with query_profile(function_name):
            return function(**clean_args)
    except TypeError:
        logger.error(
            "Parameter error executing '%s' with arguments %s\n%s",
            function_name, arguments, traceback.format_exc()
        )
        return {"status": "error", "message": "Analysis failed. Please check the parameters and try again."}
    except Exception:
        logger.error(
            "Unexpected error executing '%s' with arguments %s\n%s",
            function_name, arguments, traceback.format_exc()
        )
        return {"status": "error", "message": "Analysis temporarily unavailable. Please try again."}
