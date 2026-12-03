"""Only English questions are supported in this phase: other scripts get a polite fixed reply, nothing is run."""
from unittest.mock import patch

import pytest

from llm import assistant


@pytest.mark.parametrize("query", [
    "HMC-2の昨日のOEEを教えてください。",          # Japanese
    "HMC-2 का कल का OEE क्या है?",                  # Hindi
    "HMC-2 ನ ನಿನ್ನೆಯ OEE ಎಷ್ಟು?",                    # Kannada
    "HMC-2 的昨天 OEE 是多少？",                     # Chinese
])
def test_non_english_questions_get_the_english_only_reply(monkeypatch, query):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    with patch.object(assistant, "_execute_and_respond") as run, \
            patch.object(assistant, "select_function") as route, \
            patch.object(assistant, "classify_query") as classify:
        r = assistant.process_query(query)
    assert r["reply"] == assistant.ENGLISH_ONLY_REPLY
    run.assert_not_called(); route.assert_not_called(); classify.assert_not_called()


@pytest.mark.parametrize("query", [
    "What was the OEE of HMC-2 yesterday?",
    "OEE of STAR-02(SR-32) on 2026-11-12",
    "Café OEE of TC-28",
    "12345",
    "",
])
def test_english_and_latin_questions_are_not_blocked(query):
    assert assistant._is_non_english(query) is False


@pytest.mark.parametrize("query", [
    "Wie hoch war die OEE von HMC-2 gestern?",              # German
    "Zeige mir den Stillstand von TC-28 letzte Woche",
    "Quel est le OEE de HMC-2 hier ?",                      # French
    "¿Cuál fue la producción de HMC-2 ayer?",               # Spanish
    "Qual è il fermo macchina di VC-9 ieri?",               # Italian
    "Wat was de productie van HMC-2 gisteren?",             # Dutch
])
def test_other_latin_script_languages_get_the_english_only_reply(query):
    assert assistant._is_non_english(query) is True


@pytest.mark.parametrize("query", [
    "Why was VC-9 idle yesterday?", "Show me the alarms of TC-31 in October", "status of VC machines",
    "production of DCMC-1 yesterday", "Is this live or simulated data?", "oee",
])
def test_english_questions_with_any_machine_names_pass(query):
    assert assistant._is_non_english(query) is False
