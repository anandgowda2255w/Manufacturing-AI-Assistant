import pytest

from backend.function_registry import (
    get_plant_production_summary,
)


def test_production_function_exists():
    assert callable(get_plant_production_summary)




def test_registry_functions_callable():
    functions = [
        get_plant_production_summary,
    ]

    for fn in functions:
        assert callable(fn)


def test_maintenance_functions_are_removed():
    from backend.function_registry import FUNCTION_REGISTRY
    assert not [name for name in FUNCTION_REGISTRY if "maintenance" in name]
