"""A misspelt date word is corrected, so it is never read as "no period" (which defaults to the full history)."""
from unittest.mock import patch

import pytest

from llm import assistant
from llm.date_resolver import correct_date_typos


@pytest.mark.parametrize("query,expected", [
    ("wat is teh prodution of hmc2 yestarday", "wat is teh prodution of hmc2 yesterday"),
    ("OEE of HMC-2 yesterdy", "OEE of HMC-2 yesterday"),
    ("downtime todya", "downtime today"),
    ("OEE last mnoth", "OEE last month"),
    ("OEE in septmber 2026", "OEE in september 2026"),
    ("production of TC-28 tommorow", "production of TC-28 tomorrow"),
    ("OEE of H-TURN65 on wendesday", "OEE of H-TURN65 on wednesday"),
])
def test_misspelt_date_words_are_corrected(query, expected):
    assert correct_date_typos(query) == expected


@pytest.mark.parametrize("query", [
    "production currently", "list machines", "OEE of the match", "total downtime last week",
    "OEE of STAR monthy", "status of machine VC-37", "performance of DCMC-1", "availability of TMC-2",
    "quality of vtl-4", "rejections of CY-52", "OEE of HMC-2 yesterday",
])
def test_other_words_and_machine_names_are_left_alone(query):
    assert correct_date_typos(query) == query


def test_the_pipeline_uses_the_corrected_period(monkeypatch):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls = []

    def run(fn, args, *a, **k):
        calls.append(dict(args))
        return {"reply": "(ran)", "function_name": fn, "arguments": args}
    seen = []
    real = assistant._resolve_dates_from_query

    def spy(query, *a, **k):
        seen.append(query)
        return real(query, *a, **k)
    with patch.object(assistant, "_execute_and_respond", run), \
            patch.object(assistant, "_resolve_dates_from_query", spy):
        assistant.process_query("OEE of _DIGIFAC00001D01M13 on 2026-05-10 and yestarday")
    assert seen and all("yestarday" not in q for q in seen)
