"""The conversational rewrite keeps every machine ID exactly; the IDs come from the machine registry, not a fixed
pattern in code."""
from llm.humanize import _id_stem, verify

IDS = ["_FACTORY00001D01M01", "_FACTORY00001D01M07", "_FACTORY00001D01M38"]
SOURCE = "TC-28 (_FACTORY00001D01M07) had 3.2 hours of downtime yesterday."


def test_a_reply_keeping_the_id_is_accepted():
    assert verify("TC-28 (_FACTORY00001D01M07) was down for 3.2 hours yesterday.", SOURCE, IDS) is None


def test_a_dropped_id_is_rejected():
    assert verify("TC-28 was down for 3.2 hours yesterday, mostly idle time.", SOURCE, IDS).startswith(
        "machine IDs dropped")


def test_an_altered_id_is_rejected():
    reason = verify("TC-28 (FACTORY00001D01M7) was down for 3.2 hours yesterday.", SOURCE, IDS)
    assert reason and reason.startswith("machine ID")


def test_the_id_stem_comes_from_the_registry():
    assert _id_stem(IDS) == "factory00001d01m"
    assert _id_stem(["VC-01", "VTL-02"]) == ""          # nothing shared: ordinary words are never IDs
    assert verify("Lathe ran for 3.2 hours yesterday as reported.", "Lathe ran 3.2 hours yesterday.",
                  ["VC-01", "VTL-02"]) is None
