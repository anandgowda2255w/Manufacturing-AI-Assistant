"""24 Nov 2026: answers are written as a bold opening sentence and a short connected paragraph - no bullet dumps -
and every recorded name stays exactly as FactoryDB has it (no tidied or shortened reason, alarm or machine names)."""
from unittest.mock import patch

import llm.humanize as h

SOURCE = ("**NOVA-02(SR-32) had 11:42:55 of downtime** on 2026-11-20. The largest recorded reason was "
          "**Setting Time(M2)** (05:01:00, 43% of the downtime). The next largest reasons were CLOSE A- Machine "
          "Cleaning (Maximum 15 Minutes) (01:37:30, 14%), Others(M999) (01:16:45, 11%) and Failure to be "
          "Repaired(M4) (00:52:55, 8%). HMC -2 is not part of this answer. The machine was offline "
          "(no power / no signal) for 00:22:45.")
GOOD = ("**NOVA-02(SR-32) was down for 11:42:55 on 2026-11-20.** Setting Time(M2) took the largest share, 05:01:00 "
        "(43% of the downtime), followed by CLOSE A- Machine Cleaning (Maximum 15 Minutes) at 01:37:30 (14%), "
        "Others(M999) at 01:16:45 (11%) and Failure to be Repaired(M4) at 00:52:55 (8%).\n\n"
        "_Offline time of 00:22:45 is not counted as downtime._")
NAMES = ["NOVA-02(SR-32)", "HMC -2"]


def _verify(reply):
    with patch.object(h, "_machine_names", lambda: NAMES):
        return h.verify(reply, SOURCE, machine_ids=[])


def test_a_well_written_reply_with_exact_names_is_kept():
    assert _verify(GOOD) is None


def test_a_tidied_or_shortened_name_is_rejected():
    assert "Setting Time(M2)" in _verify(GOOD.replace("Setting Time(M2)", "Setting time (M2)"))
    assert "Maximum 15 Minutes" in _verify(GOOD.replace("CLOSE A- Machine Cleaning (Maximum 15 Minutes)",
                                                       "Machine Cleaning"))


def test_a_machine_name_must_keep_its_factory_data_spacing():
    src = SOURCE + " HMC -2 recorded OEE of 38.46%."
    with patch.object(h, "_machine_names", lambda: NAMES):
        assert h.verify(GOOD + " HMC -2 recorded 38.46%.", src, machine_ids=[]) is None
        assert "HMC -2" in h.verify(GOOD + " HMC-2 recorded 38.46%.", src, machine_ids=[])


def test_bullet_lists_are_rejected():
    listed = ("**NOVA-02(SR-32) was down for 11:42:55 on 2026-11-20.**\n\n- Setting Time(M2): 05:01:00 (43%)\n"
              "- Others(M999): 01:16:45 (11%).")
    assert _verify(listed) == "reply uses a list layout"


def test_invented_explanations_are_rejected():
    assert "claims" in _verify(GOOD.replace("Setting Time(M2) took", "Downtime was dominated by Setting Time(M2), "
                                                                     "which took"))


def test_model_dashes_become_plain_hyphens():
    assert h.normalise_dashes("NOVA‑02(SR‑32)") == "NOVA-02(SR-32)"


def test_the_prompt_asks_for_a_bold_opening_and_no_lists():
    assert "**bold**" in h.PROMPT and "No bullet points" in h.PROMPT and "character for character" in h.PROMPT
