"""Questions about the data itself are answered from the deployment's facts (data source setting, recorded range,
the user's machines, uploads not supported), never from the model's general knowledge."""
from unittest.mock import patch

import pytest

from llm import assistant, data_profile

_MACHINES = [{"machine_id": "_D01", "machine_name": "VC-9"}, {"machine_id": "_D02", "machine_name": "VC-37"},
             {"machine_id": "_D03", "machine_name": "HMC -2"}]


@pytest.fixture(autouse=True)
def _fresh_cache():
    data_profile._cache.clear()
    yield
    data_profile._cache.clear()


def _profile(monkeypatch, source, user_id=None, authorized=None):
    monkeypatch.setenv("MFGAI_DATA_SOURCE", source)
    with patch("llm.machine_resolver.MachineResolver.all_machines", return_value=_MACHINES), \
            patch("analytics.analytics_engine.get_db_date_range",
                  return_value={"min_date": "2023-01-12", "max_date": "2026-11-17"}):
        return data_profile.build_profile(user_id, authorized=authorized)


@pytest.mark.parametrize("query", [
    "Is this live machine data or simulated data?", "Is this real data?", "Where does your data come from?",
    "What period of data do you have?", "Can I upload an Excel file?", "How many machines are there in the plant?",
    "how up to date is the data", "what is the data source",
])
def test_data_questions_are_recognised(query):
    assert data_profile.is_data_question(query)


@pytest.mark.parametrize("query", [
    "Which machines are in alarm?", "OEE of HMC-2 yesterday", "status of VC machines", "live status of TC-28",
    "production of all machines last week", "compare HMC-2 and VC-9",
])
def test_analysis_questions_are_not_data_questions(query):
    assert not data_profile.is_data_question(query)


def test_simulated_deployment_says_simulated(monkeypatch):
    text = data_profile.profile_text(_profile(monkeypatch, "simulated"))
    assert "machine simulator (simulated values, not real machines)" in text
    assert "from 12-Jan-2023 to 17-Nov-2026" in text
    assert "Uploading files or data: not supported" in text and "Forecasts or predictions: not supported" in text
    assert "VC (2)" in text


def test_real_deployment_says_real_plant_data(monkeypatch):
    text = data_profile.profile_text(_profile(monkeypatch, ""))
    assert "real FactoryDB plant data" in text and "simulator" not in text


def test_machines_are_limited_to_the_users_access(monkeypatch):
    profile = _profile(monkeypatch, "simulated", user_id=7, authorized=lambda uid, mid: mid != "_D03")
    assert profile["machine_count"] == 2 and "HMC -2" not in profile["machine_names"]


def test_a_data_question_is_answered_from_the_facts(monkeypatch):
    monkeypatch.setenv("MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    prompts = []
    with patch.object(data_profile, "build_profile", return_value=_profile(monkeypatch, "simulated")), \
            patch.object(assistant, "ask_llm", side_effect=lambda p, **k: prompts.append(p) or "It is simulated."), \
            patch.object(assistant, "classify_query") as classify, \
            patch.object(assistant, "_execute_and_respond") as run:
        r = assistant.process_query("Is this live machine data or simulated data?")
    assert r["reply"] == "It is simulated."
    classify.assert_not_called(); run.assert_not_called()
    assert "machine simulator (simulated values, not real machines)" in prompts[0]
    assert "if something is not listed, say you don't know" in prompts[0]
