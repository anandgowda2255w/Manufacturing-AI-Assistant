"""Several named machines are all answered; names that are not configured are reported and left out, the rest is
answered - for status, past status and the machine-only analyses."""
from unittest.mock import patch

import pytest

from llm import assistant
from llm.machine_resolver import MachineResolver

_NAMES = ["HMC -2", "TC-28", "TC-31", "VC-9", "VC-37"]


@pytest.fixture
def resolver():
    r = MachineResolver()
    machines = [{"machine_id": f"_D{i:02d}", "machine_name": n} for i, n in enumerate(_NAMES, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


def _mentions(resolver):
    def find(text, **kwargs):
        from llm.machine_resolver import find_machine_names
        return find_machine_names(text, resolver.all_machines())
    return find


@pytest.mark.parametrize("query,function", [
    ("status of HMC-2, TC-28 and VC-9", "get_current_machine_status"),
    ("status of HMC-2 and TC-28 yesterday", "get_status_history"),
    ("alarms of TC-28 and VC-9 yesterday", "get_alarm_analytics"),
    ("setup time of TC-28 and VC-9 last week", "get_plant_setup_time"),
])
def test_every_named_machine_is_answered(resolver, query, function):
    with patch.object(assistant, "extract_machine_mentions", side_effect=_mentions(resolver)):
        selection = assistant._named_machines_selection(query)
    assert selection and selection["function"] == function
    assert len(selection["arguments"]["machine_ids"]) == query.count("-")


@pytest.mark.parametrize("query", ["compare HMC-2 and TC-28", "which machine has the highest OEE, HMC-2 or TC-28",
                                   "OEE of HMC-2 and TC-28 yesterday", "status of HMC-2"])
def test_comparisons_measures_with_their_own_comparison_and_single_machines_are_left_alone(resolver, query):
    with patch.object(assistant, "extract_machine_mentions", side_effect=_mentions(resolver)):
        assert assistant._named_machines_selection(query) is None


@pytest.mark.parametrize("query,unknown", [
    ("OEE of HMC-2, ABC-1 and TC-28 yesterday", ["ABC-1"]),
    ("production of XYZ-99 and QQ-5 yesterday", ["XYZ-99", "QQ-5"]),
    ("status of HMC-2, XYZ-99 & TC-28", ["XYZ-99"]),
    ("downtime of HMC-2 vs FOO-7", ["FOO-7"]),
])
def test_unknown_names_anywhere_in_a_list_are_reported(resolver, query, unknown):
    assert [w for w, _ in resolver.unknown_names(query)] == unknown


@pytest.mark.parametrize("query", ["OEE for Q3 and Q4", "downtime between 2026-11-01 and 2026-11-05",
                                   "compare shift A and shift B for HMC-2", "OEE of HMC-2 and program O9004",
                                   "OEE and downtime of HMC-2 and TC-28 yesterday"])
def test_dates_shifts_programs_and_measure_lists_are_not_machine_names(resolver, query):
    assert resolver.unknown_names(query) == []


def test_wrong_names_are_reported_and_the_rest_answered(resolver):
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "extract_machine_mentions", side_effect=_mentions(resolver)), \
            patch.object(assistant, "process_query", return_value={"reply": "Status of 2 machines."}) as pipeline:
        r = assistant.process_query_for_user("status of HMC-2, XYZ-99 and TC-28", user_id=1)
    asked = pipeline.call_args[0][0]
    assert "XYZ-99" not in asked and "HMC-2" in asked and "TC-28" in asked
    assert r["reply"].startswith("There is no machine called XYZ-99 in the system, so it is not included.")
