"""Reference check: single-pass request bundles vs the original per-metric FactoryDB SQL, on the real DB.

Read-only. The reference side runs each original PostgresRepository method (its own evaluation of
FactoryDB's CreateMachineView SELECT) with a long statement timeout; the candidate side is
RequestBundledRepository. Every value must be identical.

    python scripts/e2e/validate_request_bundles.py MACHINE_ID START END [--json out.json]
    (START/END: 'YYYY-MM-DD HH:MM:SS', END inclusive as FactoryDB uses it)
"""
import argparse, json, os, sys, time
from datetime import datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dotenv import dotenv_values

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("machine"); ap.add_argument("start"); ap.add_argument("end"); ap.add_argument("--json")
    a = ap.parse_args()
    env = dict(dotenv_values(ROOT / ".env"))
    env["MFGAI_FACTORY_STATEMENT_TIMEOUT_MS"] = "600000"
    env["MFGAI_MAX_INLINE_VIEW_DAYS"] = "400"
    os.environ.update({k: v for k, v in env.items() if v is not None})
    from factory_data.factory import build_repository_from_env
    from factory_data.request_bundles import RequestBundledRepository
    from factory_data.window import TimeWindow
    ref = build_repository_from_env(env)
    cand = RequestBundledRepository(build_repository_from_env(env), max_days=400)
    m = ref.get_machine(a.machine)
    w = TimeWindow(datetime.fromisoformat(a.start), datetime.fromisoformat(a.end))
    checks = [
        ("time_and_part_count", lambda r: r.time_and_part_count(m, w)),
        ("counter_diagnostics", lambda r: r.counter_diagnostics(m, w)),
        ("sop_rows", lambda r: sorted(repr(x) for x in r.sop_rows(m, w))),
        ("status_seconds_12", lambda r: r.status_seconds(m, w, "12")),
        ("status_seconds_13", lambda r: r.status_seconds(m, w, "13")),
        ("status_seconds_by_status", lambda r: dict(sorted(r.status_seconds_by_status(m, w).items()))),
        ("downtime_seconds_by_code", lambda r: dict(sorted(r.downtime_seconds_by_code(m, w).items()))),
        ("setup_seconds_code2", lambda r: r.downtime_seconds_for_code(m, w, "2")),
        ("load_unload_seconds_code3", lambda r: r.downtime_seconds_for_code(m, w, "3")),
        ("setup_episode_count", lambda r: r.setup_episode_count(m, w)),
    ]
    out, ref_total, cand_total, ok = [], 0.0, 0.0, True
    for name, fn in checks:
        t = time.perf_counter(); rv = fn(ref); rt = time.perf_counter() - t
        t = time.perf_counter(); cv = fn(cand); ct = time.perf_counter() - t
        ref_total += rt; cand_total += ct
        same = repr(rv) == repr(cv)
        ok &= same
        out.append({"check": name, "reference": repr(rv), "candidate": repr(cv), "identical": same,
                    "reference_s": round(rt, 2), "candidate_s": round(ct, 2)})
        print(f"{'OK  ' if same else 'DIFF'} {name:28s} ref {rt:6.1f}s  cand {ct:6.1f}s  {repr(rv)[:110]}"
              + ("" if same else f"\n      candidate: {repr(cv)[:200]}"), flush=True)
    # alarm record counts: FactoryDB GetAlarmCount type-1 unit (status 13 view rows, codes NA/-1 excluded)
    t = time.perf_counter(); eps = ref.alarm_episodes(m, w); rt = time.perf_counter() - t
    ref_alarm = {}
    for e in eps.episodes:
        if e.alarm_code not in {"NA", "-1"}:
            ref_alarm[e.alarm_code] = ref_alarm.get(e.alarm_code, 0) + 1
    t = time.perf_counter(); ca = {k: v["count"] for k, v in cand.alarm_code_counts(m, w).items()}; ct = time.perf_counter() - t
    same = dict(sorted(ref_alarm.items())) == dict(sorted(ca.items()))
    ok &= same
    out.append({"check": "alarm_record_counts", "reference": repr(dict(sorted(ref_alarm.items()))),
                "candidate": repr(dict(sorted(ca.items()))), "identical": same,
                "reference_s": round(rt, 2), "candidate_s": round(ct, 2)})
    print(f"{'OK  ' if same else 'DIFF'} alarm_record_counts          ref {rt:6.1f}s  cand {ct:6.1f}s  {dict(sorted(ref_alarm.items()))}")
    print(f"TOTAL reference {ref_total:.1f}s (one view evaluation per metric)  candidate {cand_total:.1f}s  "
          f"{'ALL IDENTICAL' if ok else 'DIFFERENCES FOUND'}")
    if a.json:
        Path(a.json).write_text(json.dumps({"machine": a.machine, "start": a.start, "end": a.end, "checks": out,
                                            "identical": ok, "reference_total_s": ref_total,
                                            "candidate_total_s": cand_total}, indent=1), encoding="utf-8")
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
