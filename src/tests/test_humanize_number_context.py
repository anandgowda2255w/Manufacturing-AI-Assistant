"""The conversational rewrite may not reuse a verified figure for a different claim (2026-12-01 shift run, SF10:
"the plant (37 machines)" became "shift C had the largest share of machines (37)")."""
from llm.humanize import verify

PLANT = ("**Shift C has the highest OEE on the plant (37 machines)** on 2026-11-30: **41.69%**.\n\n"
         "Across the shifts, OEE was shift A 40.40%, shift B 41.53% and shift C 41.69%.")
PRODUCTION = ("**Shift B has the highest production on HMC -2** on 2026-11-30: **246 parts**.\n\n"
              "Across the shifts, production was shift A 243 parts, shift B 246 parts and shift C 209 parts. "
              "Downtime was shift A 04:02:30 and shift B 03:57:35.")


def _check(reply, source):
    return verify(reply, source, machine_ids=[])


def test_a_count_moved_onto_a_new_claim_is_rejected():
    reply = ("**Shift C had the highest OEE on 2026-11-30, with 41.69%.** Across the three shifts, OEE was 40.40% for "
             "shift A, 41.53% for shift B and 41.69% for shift C. Shift C also had the largest share of machines (37) "
             "operating at that level.")
    assert _check(reply, PLANT) == "numbers used for something else: 37"


def test_the_count_kept_with_its_unit_is_accepted():
    reply = ("**Across the plant's 37 machines, shift C had the highest OEE on 2026-11-30 at 41.69%.** Shift B "
             "followed at 41.53% and shift A at 40.40%.")
    assert _check(reply, PLANT) is None


def test_a_percentage_must_stay_a_percentage():
    reply = ("**Shift C led the plant (37 machines) on 2026-11-30 at 41.69%.** Shift B reached 41.53 and shift A "
             "40.40%, so the shifts were close.")
    assert _check(reply, PLANT) == "numbers used for something else: 41.53"


def test_a_different_unit_word_is_rejected():
    reply = ("**Shift B produced the most on HMC -2 on 2026-11-30, with 246 pieces.** Shift A made 243 parts and "
             "shift C 209 parts. Downtime was shift A 04:02:30 and shift B 03:57:35.")
    assert _check(reply, PRODUCTION) == "numbers used for something else: 246"


def test_singular_and_plural_units_dates_and_times_are_accepted():
    reply = ("**Shift B had the highest production on HMC -2 on 2026-11-30, at 246 parts.** Shift A was close behind "
             "with 243 parts and shift C made 209 parts. Downtime was 04:02:30 in shift A and 03:57:35 in shift B.")
    assert _check(reply, PRODUCTION) is None
