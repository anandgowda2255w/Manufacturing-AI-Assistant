"""A machine the user explicitly names but FactoryDB does not have is reported, even when the name looks like no
configured machine ("XYZ-99"), and is never answered as the whole plant."""
from unittest.mock import patch

import pytest

from llm import assistant
from llm.machine_resolver import MachineResolver

_NAMES = ["HMC -2", "NOVA-02(SR-32)", "CY-52", "VC-9", "VC-37", "VTL-4", "H-TURN65", "TC-31"]


def _resolver():
    r = MachineResolver()
    machines = [{"machine_id": f"_D{i:02d}", "machine_name": n} for i, n in enumerate(_NAMES, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


@pytest.mark.parametrize("query,unknown", [
    ("What is the status of Machine XYZ-99", [("XYZ-99", None)]),
    ("status of XYZ-99", [("XYZ-99", None)]),
    ("OEE for ABC123 last week", [("ABC123", None)]),
    ("downtime of machine QWE-7 yesterday", [("QWE-7", None)]),
    ("production for a machine called ZZ9 in October", [("ZZ9", None)]),
    ("status of machine VC-99", [("VC-99", "VC-37")]),        # look-alike: reported once, with the closest
])
def test_explicitly_named_unknown_machines_are_reported(query, unknown):
    assert _resolver().unknown_names(query) == unknown


@pytest.mark.parametrize("query", [
    "What is the status of HMC-2",
    "OEE of h-turn65 for last week",
    "status of machine NOVA-02(SR-32)",
    "OEE for Q3", "downtime for H1 2026", "OEE for FY2026", "production for week45",
    "downtime for shift2 of TC-31", "rejections for Oct-2026", "OEE for September2026",
    "status of program O9004", "OEE of top3 machines", "OEE of the plant for last month",
    "status of _D03", "status of all machines",
])
def test_known_machines_periods_and_other_words_are_not_reported(query):
    assert _resolver().unknown_names(query) == []


def test_an_unknown_machine_alone_gets_a_plain_reply_not_plant_data():
    resolver = _resolver()
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "extract_machine_mentions", return_value=[]):
        note, asked = assistant._unknown_machine_note("What is the status of Machine XYZ-99")
    assert note == "There is no machine called XYZ-99 in FactoryDB. Ask again with the machine's configured name."
    assert asked is None


def test_process_query_for_user_does_not_run_the_plant_status():
    resolver = _resolver()
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "extract_machine_mentions", return_value=[]), \
            patch.object(assistant, "process_query") as pipeline:
        result = assistant.process_query_for_user("What is the status of Machine XYZ-99", user_id=1)
    pipeline.assert_not_called()
    assert "There is no machine called XYZ-99 in the system" in result["reply"]
