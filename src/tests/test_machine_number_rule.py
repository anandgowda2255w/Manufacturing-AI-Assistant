"""Spelling tolerance applies to the letters of a machine name only: a different number is a different machine."""
from unittest.mock import patch

import pytest

from llm.machine_resolver import MachineResolver

_NAMES = ["HMC -2", "VC-9", "VC-37", "TC-28", "TC-31", "H-TURN65", "STAR-02(SR-32)", "DCMC-1"]


@pytest.fixture
def resolver():
    r = MachineResolver()
    machines = [{"machine_id": f"_DIGIFAC00001D01M{i:02d}", "machine_name": n} for i, n in enumerate(_NAMES, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


@pytest.mark.parametrize("raw,name", [("hmc2", "HMC -2"), ("hmcc-2", "HMC -2"), ("hturn65", "H-TURN65"),
                                      ("tc 28", "TC-28"), ("vc9", "VC-9"), ("dcmc1", "DCMC-1"),
                                      ("_DIGIFAC00001D01M04", "TC-28")])
def test_names_ids_and_letter_typos_resolve(resolver, raw, name):
    mid, _ = resolver.id_from_name_or_id(raw)
    assert resolver.get_display_name(mid) == name


@pytest.mark.parametrize("raw", ["VC-99", "TC-99", "VC-3", "HMC-22", "_DIGIFAC00001D01M99", "XYZ-99"])
def test_a_different_number_is_never_another_machine(resolver, raw):
    assert resolver.id_from_name_or_id(raw) == (None, [])
