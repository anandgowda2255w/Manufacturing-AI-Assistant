"""Every analysis mixed with every other one (review 20 Nov 2026): "oee of vc-9 yesterday and downtime for the same"
was refused, "oee and downtime comparison of hmc-2 yesterday" was refused, "production summary of hmc-2 for last
month and setuptime of vc-9 yesterday" dropped the production part, and "oee and work order production" ran
part-wise OEE. A question asking for several analyses is answered part by part - any analysis with any other, in
any of the usual wordings, up to four parts - and no part is ever dropped or replaced by another."""
import itertools
import re
import threading
import time

import pytest

from llm import mixed_questions as mq
from llm import multi_measure

# analysis -> how users write it (spelling variants included)
WORDING = {
    "oee": ["oee"],
    "production": ["production summary", "production"],
    "downtime": ["downtime", "down time"],
    "rejection": ["rejections"],
    "setup": ["setup time", "setuptime"],
    "alarm": ["alarm history"],
    "partwise": ["part-wise oee", "partwise oee"],
    "operatorwise": ["operator-wise oee"],
    "workorder": ["work order production"],
    "orderprogress": ["production order progress"],
    "statushistory": ["status history"],
    "status": ["current status"],
    "coverage": ["data coverage"],
}
_MACHINES = {"hmc-2": "M1", "vc-9": "M2", "tc-28": "M3", "vtl-4": "M4"}
_DATES = {"yesterday": ("2026-11-19", "2026-11-19"), "last month": ("2026-10-01", "2026-10-31"),
          "last week": ("2026-11-09", "2026-11-15")}


def _mentions(text):
    found = [(m.start(), mid) for key, mid in _MACHINES.items()
             for m in re.finditer(rf"(?<![\w-]){re.escape(key)}(?![\w-])", text, re.I)]
    return list(dict.fromkeys(mid for _, mid in sorted(found)))


def _dates(text):
    for key, (s, e) in _DATES.items():
        if key in text.lower():
            return {"start_date": s, "end_date": e}
    return {}


def _plan(q, force=False):
    return mq.plan(q, mentions=_mentions, dates=_dates, family_of=lambda t: None,
                   plant_scope=lambda t: bool(re.search(r"\bplant\b", t, re.I)), force=force)


def _when(cap, period="yesterday"):
    return "" if cap == "status" else f" {period}"


STYLES = {
    # same machine and period
    "list": lambda a, b: f"{a} and {b} of HMC-2 yesterday",
    "same": lambda a, b: f"what is the {a} of HMC-2 yesterday and {b} for the same",
    "compare_it": lambda a, b: f"what is {a} of HMC-2 yesterday and compare it with HMC-2 {b}",
    "comparison": lambda a, b: f"{a} and {b} comparison of HMC-2 yesterday",
    "its": lambda a, b: f"{a} of HMC-2 yesterday and its {b}",
    "also": lambda a, b: f"{a} of HMC-2 yesterday, also {b}",
    # their own machine and period each
    "own_scope": lambda a, b: f"{a} of HMC-2 for last month and {b} of VC-9 yesterday",
    "two_machines": lambda a, b: f"{a} of HMC-2 and {b} of VC-9 yesterday",
    # other joining words, a new sentence, and no joining word at all
    "then": lambda a, b: f"{a} of HMC-2 yesterday then {b} of VC-9",
    "along_with": lambda a, b: f"{a} of HMC-2 yesterday along with {b} of VC-9 last week",
    "with": lambda a, b: f"{a} of HMC-2 yesterday with {b} of VC-9 last week",
    "vs": lambda a, b: f"{a} of HMC-2 yesterday vs {b} of VC-9 yesterday",
    "sentence": lambda a, b: f"show me {a} for HMC-2 yesterday. also {b} of VC-9",
    "bare": lambda a, b: f"{a} {b} of HMC-2 yesterday",
}
PAIRS = [(a, b) for a, b in itertools.permutations(WORDING, 2)]


def _phrases(a, b):
    # every spelling of the first analysis with the main spelling of the second, and the other way round
    out = {(wa, WORDING[b][0]) for wa in WORDING[a]} | {(WORDING[a][0], wb) for wb in WORDING[b]}
    return sorted(out)


def _check(question, wanted):
    """Every analysis asked is answered by a part of its own (or by the measure list, which answers them all)."""
    parts = _plan(question)
    if parts is None:
        listed = multi_measure.shift_measures(question) or multi_measure.measures_named(question)
        assert all(c in mq.LISTED_MEASURES for c in wanted), f"{question!r}: not split, not a measure list"
        assert set(listed) == {mq.LISTED_MEASURES[c] for c in wanted}, f"{question!r}: measure list drops a part"
        return
    assert [p.capability for p in parts] == list(wanted), question
    for p in parts:
        text = p.question(lambda m: {v: k.upper() for k, v in _MACHINES.items()}[m])
        assert p.machines, f"{question!r}: part {text!r} has no machine"
        if p.capability == "status":
            assert p.start is None, f"{question!r}: current status took a period"
        else:
            assert p.start, f"{question!r}: part {text!r} has no period"
        assert not re.search(r"\bthe same\b|\bcompare it\b|\bits\b|\bcomparison\b", text, re.I), text


@pytest.mark.parametrize("a,b", PAIRS, ids=[f"{a}+{b}" for a, b in PAIRS])
@pytest.mark.parametrize("style", list(STYLES))
def test_any_two_analyses_in_any_wording_are_both_answered(a, b, style):
    for wa, wb in _phrases(a, b):
        q = STYLES[style](wa, wb)
        if "status" in (a, b) and style in ("own_scope",):
            q = q.replace(" for last month", "") if a == "status" else q.replace(" yesterday", "")
        _check(q, (a, b))


@pytest.mark.parametrize("caps", [
    ("oee", "downtime", "production"), ("oee", "rejection", "setup"), ("production", "downtime", "status"),
    ("partwise", "operatorwise", "downtime"), ("oee", "downtime", "production", "rejection"),
    ("workorder", "statushistory", "alarm"), ("coverage", "oee", "orderprogress", "setup"),
])
def test_three_and_four_parts_are_all_answered(caps):
    words = [WORDING[c][0] for c in caps]
    machines = ["HMC-2", "VC-9", "TC-28", "VTL-4"]
    _check(", ".join(words[:-1]) + f" and {words[-1]} of HMC-2 yesterday", caps)
    _check(", ".join(f"{w} of {m}{_when(c)}" for w, m, c in zip(words, machines, caps)), caps)


def test_five_and_six_measures_of_one_machine_are_all_answered():
    _check("oee, downtime, production, rejections and setup time of hmc-2 yesterday",
           ("oee", "downtime", "production", "rejection", "setup"))
    _check("oee, downtime, production, rejections, setup time and alarm history of hmc-2 yesterday",
           ("oee", "downtime", "production", "rejection", "setup", "alarm"))


def test_more_parts_than_answered_at_once_is_said_plainly_never_dropped():
    from llm import assistant
    p = _plan("oee, downtime, production, rejections, setup time, alarm history and status history of hmc-2 yesterday")
    assert isinstance(p, mq.TooManyParts) and p.count == 7
    r = assistant._answer_mixed(p)
    assert "7 different things" in r["reply"] and "up to 6" in r["reply"]


@pytest.mark.parametrize("question", [
    "compare oee of HMC-2 with VC-9 yesterday", "OEE of HMC-2 vs VC-9 yesterday", "OEE of HMC-2 versus VC-9 yesterday",
    "downtime of HMC-2 yesterday with reasons", "oee of hmc-2 yesterday compared to last week",
    "OEE of HMC-2 between 2026-05-01 and 2026-05-05", "production of HMC-2 then VC-9 yesterday",
])
def test_joining_words_inside_one_analysis_do_not_split_it(question):
    assert mq.split_parts(question) == [question]


@pytest.mark.parametrize("question,caps,kinds", [
    ("top 5 machines by downtime yesterday and current status of HMC-2", ("downtime", "status"), ("ranking", "")),
    ("oee trend of HMC-2 last week and downtime of VC-9 yesterday", ("oee", "downtime"), ("trend", "")),
    ("shift-wise production of HMC-2 yesterday and oee of VC-9 yesterday", ("production", "oee"), ("by shift", "")),
    ("why was oee of HMC-2 low yesterday and what is its downtime", ("oee", "downtime"), ("why", "")),
    ("compare oee of HMC-2 and VC-9 yesterday and rejections of TC-28 yesterday", ("oee", "rejection"), ("", "")),
    ("top 5 machines by oee yesterday and which machines are in alarm", ("oee", "status"), ("ranking", "")),
])
def test_ranking_trend_shift_and_why_parts_keep_their_kind(question, caps, kinds):
    from llm.question_choices import _part_label
    p = _plan(question)
    assert [x.capability for x in p] == list(caps)
    for part, kind in zip(p, kinds):
        assert kind in _part_label(part).lower()


def test_the_reported_questions():
    p = _plan("production summary of hmc-2 for last month and setup time of vc-9 yesterday")
    assert [(x.capability, x.machines, x.start, x.end) for x in p] == [
        ("production", ["M1"], "2026-10-01", "2026-10-31"), ("setup", ["M2"], "2026-11-19", "2026-11-19")]
    p = _plan("what is the oee of vc-9 yesterday and downtime for the same")
    assert [x.question(str) for x in p] == ["what is the oee of vc-9 yesterday", "downtime for M2 on 2026-11-19"]
    p = _plan("what is oee of hmc-2 yesterday and compare it with hmc-2 downtime")
    assert [x.question(str) for x in p] == ["what is oee of hmc-2 yesterday", "hmc-2 downtime on 2026-11-19"]
    p = _plan("oee and downtime comparison of hmc-2 yesterday", force=True)
    assert [x.capability for x in p] == ["oee", "downtime"]
    assert "comparison" not in p[1].question(str)


def test_a_sub_type_is_never_read_as_its_parent():
    assert mq.capabilities_in("oee and part-wise oee") == ["oee", "partwise"]
    assert mq.capabilities_in("oee and work order production") == ["oee", "workorder"]
    assert mq.capabilities_in("status history and current status") == ["statushistory", "status"]
    assert mq.capabilities_in("production order progress") == ["orderprogress"]
    assert mq.capabilities_in("Which machines are in alarm or offline") == ["status"]


def test_comparing_machines_keeps_the_comparison():
    p = _plan("comparison of oee of HMC-2 and VC-9 yesterday and rejections of TC-28 yesterday")
    assert "comparison" in p[0].question(str) and p[0].machines == ["M1", "M2"]


def test_a_plant_or_ranking_part_never_takes_a_machine_from_another_part():
    p = _plan("top 5 machines by downtime yesterday and current status of HMC-2")
    assert p[0].machines == [] and p[0].plant and p[1].machines == ["M1"]
    p = _plan("plant oee yesterday and downtime of HMC-2 yesterday")
    assert p[0].machines == [] and p[1].machines == ["M1"]


def test_the_same_analysis_asked_twice_is_one_part():
    assert _plan("availability and performance of HMC-2 yesterday") is None


def test_a_listed_measure_question_still_gets_the_combined_answer():
    assert _plan("production and downtime of HMC-2 last week") is None


def test_spelling_correction_never_swallows_the_joining_word():
    from llm.entity_vocabulary import correct_query_terms
    assert (correct_query_terms("production summary of hmc-2 for last month and setuptime of vc-9 yesterday")
            == "production summary of hmc-2 for last month and setup time of vc-9 yesterday")


def test_router_saying_several_analyses_answers_the_parts_not_pick_one(monkeypatch):
    from llm import assistant
    monkeypatch.setattr(assistant, "_measure_list_plan", lambda q: None)
    monkeypatch.setattr(assistant, "select_function", lambda *a, **k: {"intent": "multi_analytics"})
    monkeypatch.setattr(assistant, "_mixed_plan", lambda q, force=False: ["p1", "p2"] if force else None)
    monkeypatch.setattr(assistant, "_answer_mixed", lambda parts, user_id=None, chat_history=None: {"reply": f"answered {parts}"})
    r = assistant._handle_fresh_query("oee of vc-9 yesterday and downtime for the same", [], None, {}, user_id="u1")
    assert r["reply"] == "answered ['p1', 'p2']"


def test_router_saying_several_analyses_without_clear_parts_explains_how_to_ask(monkeypatch):
    from llm import assistant
    monkeypatch.setattr(assistant, "_measure_list_plan", lambda q: None)
    monkeypatch.setattr(assistant, "select_function", lambda *a, **k: {"intent": "multi_analytics"})
    monkeypatch.setattr(assistant, "_mixed_plan", lambda q, force=False: None)
    r = assistant._handle_fresh_query("everything about everything", [], None, {}, user_id="u1")
    assert r["reply"] == assistant.MULTI_ANALYTICS_REPLY and "one at a time" not in r["reply"]


def test_parts_run_at_the_same_time_and_come_back_in_order():
    from llm.pipeline_log import run_all
    started = []

    def task(i):
        started.append(threading.current_thread().name)
        time.sleep(0.3)
        return i
    t0 = time.perf_counter()
    assert run_all([lambda i=i: task(i) for i in range(4)]) == [0, 1, 2, 3]
    assert time.perf_counter() - t0 < 0.9                     # one after the other would take 1.2 s
    assert len(set(started)) == 4


def test_parallel_parts_can_be_switched_off(monkeypatch):
    from llm.pipeline_log import run_all
    monkeypatch.setenv("MFGAI_PARALLEL_PARTS", "off")
    names = []
    run_all([lambda: names.append(threading.current_thread().name)] * 2)
    assert set(names) == {threading.current_thread().name}


def test_a_busy_connection_makes_a_parallel_reader_use_an_extra_one():
    from factory_data.postgres_repository import PostgresRepository
    opened = []

    class Cur:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            time.sleep(0.3)

        def fetchall(self):
            return [(self.conn.n,)]

    class Conn:
        closed = 0

        def __init__(self):
            opened.append(self)
            self.n = len(opened)

        def cursor(self):
            return Cur(self)

        def rollback(self):
            pass

    repo = PostgresRepository.__new__(PostgresRepository)
    repo._conn, repo._connect, repo._query_lock = Conn(), Conn, threading.RLock()
    repo._render_diagnostic_sql = lambda sql, conn: str(sql)
    results = []
    threads = [threading.Thread(target=lambda: results.append(repo._q("SELECT 1"))) for _ in range(3)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.perf_counter() - t0 < 0.8                     # waiting on one connection would take 0.9 s
    assert len(opened) == 3 and sorted(r[0][0] for r in results) == [1, 2, 3]


@pytest.mark.parametrize("question", ["Show production orders availability to me", "availability performance of HMC-2",
                                      "machines running idle", "production output of HMC-2"])
def test_ordinary_words_next_to_an_analysis_are_not_a_list(question):
    assert mq.joined_analyses(question) == question


@pytest.mark.parametrize("question,ranked", [
    ("What is the oee of vc-9 and which machine has highest downtime and oee",
     ["which machine has highest downtime", "which machine has highest oee"]),
    ("top 5 machines by downtime yesterday and oee", ["top 5 machines by downtime yesterday", "top 5 machines by oee"]),
    ("which machine has the lowest oee and rejections last week",
     ["which machine has the lowest oee", "which machine has the lowest rejections last week"]),
])
def test_a_measure_listed_after_a_ranking_is_ranked_too(question, ranked):
    parts = _plan(question)
    rankings = [p for p in parts if p.plant]
    assert [p.text for p in rankings] == ranked
    assert all(p.machines == [] for p in rankings)


def test_a_measure_with_its_own_machine_after_a_ranking_is_not_ranked():
    p = _plan("which machine has highest downtime and oee of HMC-2 yesterday")
    assert p[1].text == "oee of HMC-2 yesterday" and p[1].machines == ["M1"] and not p[1].plant
