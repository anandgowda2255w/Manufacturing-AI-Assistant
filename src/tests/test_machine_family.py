"""Machine families: "VC machines" / "all TC" / "the VC family" run the analysis for every machine of that family;
a bare prefix ("status of VC", "OEE of VC") says how many machines start with it and asks which one."""
from unittest.mock import patch

import pytest

from dashboard.reports import report_file_name, report_metadata
from llm import assistant
from llm.answer_builder import family_wording
from llm.machine_resolver import MachineResolver

_NAMES = ["HMC -2", "VC-9", "VC-37", "VC-6", "TC-28", "TC-31", "TC-24", "STAR", "STAR-02(SR-32)", "CY-52"]


@pytest.fixture
def resolver():
    r = MachineResolver()
    machines = [{"machine_id": f"_D{i:02d}", "machine_name": n} for i, n in enumerate(_NAMES, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


@pytest.mark.parametrize("text,family,count", [
    ("status of VC machines", "VC", 3),
    ("OEE of all TC last week", "TC", 3),
    ("downtime of the VC family yesterday", "VC", 3),
    ("alarms of all the TCs", "TC", 3),
    ("OEE of VCs machines", "VC", 3),
    ("production of STAR machines", "STAR", 2),
    ("status of every tc", "TC", 3),
])
def test_family_requests_are_recognised(resolver, text, family, count):
    found = resolver.family_in_text(text)
    assert found and found[0] == family and len(found[1]) == count


@pytest.mark.parametrize("text", [
    "status of VC",                 # bare prefix: ambiguous, not a family request
    "OEE of all machines",          # the plant, not a family
    "status of all VC-9",           # a machine, not a family
    "status of HMC machines",       # one machine is not a family
    "OEE of CY machines",
])
def test_non_family_wording_is_not_a_family(resolver, text):
    assert resolver.family_in_text(text) is None


def _spy():
    calls = []

    def run(fn, args, *a, **k):
        calls.append((fn, dict(args)))
        return {"reply": "(ran)", "function_name": fn, "arguments": args}
    return calls, run


@pytest.mark.parametrize("query,function", [
    ("status of VC machines", "get_current_machine_status"),
    ("OEE of all TC machines from 2026-05-01 to 2026-05-07", "get_oee_analytics"),
    ("downtime of the VC family on 2026-05-10", "get_downtime_analytics"),
    ("rejections of every TC in May 2026", "get_rejection_analytics"),
])
def test_family_questions_run_for_every_family_machine(resolver, monkeypatch, query, function):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls, run = _spy()
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "_execute_and_respond", run):
        r = assistant.process_query(query)
    assert calls, r.get("reply")
    fn, args = calls[0]
    family = "VC" if "VC" in query else "TC"
    assert fn == function and args["machine_family"] == family
    assert sorted(args["machine_ids"]) == sorted(m["machine_id"] for m in resolver.family(family))


@pytest.mark.parametrize("query", ["status of VC", "OEE of VC yesterday"])
def test_a_bare_prefix_lists_the_family_and_asks(resolver, monkeypatch, query):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls, run = _spy()
    selection = {"intent": "manufacturing",
                 "function": "get_current_machine_status" if "status" in query else "calculate_oee",
                 "arguments": {"machine_id": "VC"}}
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "_execute_and_respond", run), \
            patch.object(assistant, "select_function", return_value=selection):
        r = assistant.process_query(query)
    assert calls == []
    assert r["reply"].startswith("There are 3 machines whose names start with **VC**. Which one do you mean?")
    assert 'ask for "all VC machines"' in r["reply"]


def test_family_answers_name_the_family_not_the_plant():
    text = family_wording("Plant‑wide OEE on 16-Nov was 42.89% across 9 machines; it holds plant OEE back. "
                          "The plant recorded 3 rejections, giving a plant OEE of 40%.", "TC")
    assert "TC machines' OEE on 16-Nov was 42.89% across 9 machines" in text
    assert "holds TC machines' OEE back" in text and "The TC machines recorded 3" in text
    assert "giving a combined OEE of 40%" in text and "lant" not in text


def test_family_exports_show_the_family():
    args = {"machine_ids": ["_D05", "_D06", "_D07"], "machine_family": "TC",
            "start_date": "2026-11-16", "end_date": "2026-11-16"}
    meta = report_metadata("get_oee_analytics", args)
    assert (meta["scope"], meta["machines"]) == ("Machine family", "TC machines (3)")
    assert "_TC-machines_2026-11-16.pdf" in report_file_name({"function_name": "get_oee_analytics",
                                                             "arguments": args}, "pdf")


@pytest.mark.parametrize("text,label,count", [
    ("status of tc and vc machine", "TC and VC", 6),
    ("status of TC and VC machines", "TC and VC", 6),
    ("downtime of all TC and VC last week", "TC and VC", 6),
    ("OEE of TC, VC and STAR machines", "TC, VC and STAR", 8),
    ("status of HMC and VC machines", "HMC and VC", 4),          # one machine plus a family
])
def test_several_listed_families_are_combined(resolver, text, label, count):
    found = resolver.family_in_text(text)
    assert found and found[0] == label and len(found[1]) == count


def test_a_bare_list_without_a_family_word_is_not_a_family(resolver):
    assert resolver.family_in_text("status of tc and vc") is None
    assert resolver.family_in_text("compare HMC-2 and TC-28") is None
