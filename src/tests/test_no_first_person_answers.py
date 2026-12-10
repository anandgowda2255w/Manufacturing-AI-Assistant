"""Test run 24 Nov 2026: "We produced 1,515 parts today across 37 machines." Answers speak about the plant and its
machines, never as part of it. Every model-written reply (humanized answer, analysis reply, multi-analysis reply,
recommendations) passes claim_guard.unsupported_claims, so a reply using "we" / "our" / "us" is replaced by the
verified answer."""
import pytest

from llm.claim_guard import first_person_plural, unsupported_claims
from llm.humanize import PROMPT, verify
from llm.response_prompt import _NATURAL_TONE_RULE

SOURCE = "Plant production today: 1,515 parts across 37 machines. Top: DCMC-1 59 parts."


@pytest.mark.parametrize("reply", [
    "We produced 1,515 parts today across 37 machines.",
    "Today we've made 1,515 parts across 37 machines.",
    "Our plant made 1,515 parts today across 37 machines.",
    "DCMC-1 gave us 59 parts, the most of the 37 machines.",
    "We’re at 1,515 parts today across 37 machines.",
    "Let's look: 1,515 parts today across 37 machines.",
])
def test_first_person_plural_replies_are_rejected(reply):
    assert first_person_plural(reply)
    assert unsupported_claims(reply, SOURCE)
    assert verify(reply, SOURCE, machine_ids=[]) is not None


def test_rejected_even_when_the_question_itself_says_we():
    assert unsupported_claims("We produced 1,515 parts today.", SOURCE, "how many parts did we produce today?")


@pytest.mark.parametrize("reply", [
    "The plant produced 1,515 parts today across 37 machines; DCMC-1 led with 59 parts.",
    "DCMC-1 was the top producer with 59 parts of the plant's 1,515 today across 37 machines.",
    "Usage of 37 machines today: 1,515 parts in total, with DCMC-1 at 59.",
])
def test_plant_and_machine_wording_passes(reply):
    assert first_person_plural(reply) == []
    assert verify(reply, SOURCE, machine_ids=[]) is None


def test_prompts_ask_for_plant_wording():
    for prompt in (PROMPT, _NATURAL_TONE_RULE):
        assert "The plant produced" in prompt and '"we"' in prompt
