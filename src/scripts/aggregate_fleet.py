"""Fleet-wide aggregation of FactoryDB daily-view results into mfgai_app (backfill + incremental).

Reads FactoryDB read-only (MFGAI_FACTORY_DSN) and writes ONLY mfgai_app (MFGAI_APP_DSN, writable MFGAI
role; apply database/migrations/001_mfgai_app_aggregates.sql first). Every machine in FactoryDB's
reportable catalogue is discovered automatically; machines without history are reported, not failed.
Work is committed per chunk, so an interrupted run resumes where it stopped. Re-running never
duplicates rows (primary keys + upserts).

    python scripts/aggregate_fleet.py --mode backfill          # every machine, its whole recorded span
    python scripts/aggregate_fleet.py --mode incremental       # missing/failed days + the last 7 closed days
    python scripts/aggregate_fleet.py --mode incremental --verify-all   # full late-arriving-data check
    python scripts/aggregate_fleet.py --recheck-days 62 --verify-all-every-days 7   # nightly (run_aggregation.cmd)
    python scripts/aggregate_fleet.py --machine <ID> [--machine <ID>] --start 2025-01-01 --end 2025-12-31
    python scripts/aggregate_fleet.py --halves-only --workers 4  # one-off: plant-day half days, whole history

Plant-day half days: a plant day starts at its first shift (e.g. 07:00), so a period of plant days begins and ends
inside a calendar day. Every run also stores those edge days split at the plant day start (missing ones of the
last 62 closed days in incremental mode; all of them with --mode backfill or --halves-only), so plant-wide
periods are read entirely from mfgai_app instead of re-reading FactoryDB's raw history per request.

Late-arriving data: a stored day is recomputed when FactoryDB's raw row count or newest timestamp for that
day changed. Production-screen shifts of the changed days and of the 5 following days (FactoryDB's counter
look-back) are recomputed too. Every incremental run also re-checks ALL days stored as empty and all
shifts stored without history, so data filled into earlier empty dates is picked up on the next hourly run.
Only one run executes at a time (PostgreSQL advisory lock); runs killed before finishing are closed out.

Start-up: right after the PC boots, PostgreSQL may not accept connections yet. Connection-type failures
(unreachable, timeout, query failed) are retried every 15 s for up to --wait-for-db seconds (default 300);
configuration, sign-in and permission errors fail at once.

Full verification: re-checking every stored day costs ~10-18 s per 400 days per machine (over 30 min for the
fleet once the history spans years), so the nightly run re-checks the last --recheck-days days and does the
full --verify-all check only when the last successful full check is older than --verify-all-every-days AND the
run starts in the night window (00:00-05:59), never during a daytime catch-up after the PC was off.
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from datetime import time as datetime_time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

from factory_data import production_screen  # noqa: E402
from factory_data.aggregates import (CHUNK_DAYS, COUNTER_LOOKBACK_DAYS, AggregatedRepository,  # noqa: E402
                                build_store_from_env)
from factory_data.errors import SourceQueryFailed, SourceTimeout, SourceUnreachable, describe_error  # noqa: E402
from factory_data.factory import build_repository_from_env  # noqa: E402
from factory_data.shifts import resolve_shift_windows, shifts_from_rows  # noqa: E402

LOOKBACK_DAYS = COUNTER_LOOKBACK_DAYS
# failures that mean "database not ready yet" (e.g. just after boot); anything else is not retried
_NOT_READY = (SourceUnreachable, SourceTimeout, SourceQueryFailed)
DB_RETRY_SECONDS = 15
NIGHT_HOURS = range(0, 6)


def when_ready(action, wait_seconds, log=print, sleep=time.sleep, clock=time.monotonic):
    """Run ``action``; while the database is not ready, retry every DB_RETRY_SECONDS for up to wait_seconds."""
    deadline = clock() + max(0, wait_seconds)
    attempt = 1
    while True:
        try:
            return action()
        except _NOT_READY as exc:
            if clock() + DB_RETRY_SECONDS > deadline:
                raise
            log(f"Database not ready ({describe_error(exc)}); retrying in {DB_RETRY_SECONDS} s (attempt {attempt}).")
            sleep(DB_RETRY_SECONDS)
            attempt += 1


def full_verify_due(last_full, now, every_days) -> bool:
    """True when the nightly run should re-check every stored day (see module docstring)."""
    if not every_days or now.hour not in NIGHT_HOURS:
        return False
    return last_full is None or now - last_full >= timedelta(days=every_days)


def _days(a: date, b: date):
    return [a + timedelta(days=n) for n in range((b - a).days + 1)]



def aggregate_machine(repo, store, m, defs, args, log):
    """Aggregate one machine. Returns (days_computed, shifts_computed, status_text)."""
    if not repo._eligible(m):
        return 0, 0, "skipped: history/time-calculation type is served by direct queries"
    bounds = repo.machine_history_bounds(m.machine_id)
    last_closed = repo._last_closed_day(m.machine_id)
    if bounds.get("status") != "OK" or last_closed is None:
        return 0, 0, "no recorded history"
    first = max(args.start or bounds["min"].date(), bounds["min"].date())
    last = min(args.end or last_closed, last_closed)
    if first > last:
        return 0, 0, "no closed days in range"
    all_days = _days(first, last)
    key = repo._bundle_key(m)
    stored = store.fingerprints(m.machine_id, key)
    recheck_from = last - timedelta(days=args.recheck_days - 1)
    if getattr(args, "halves_only", False):
        # whole days are not touched: skip re-fingerprinting them (over a long history that scan alone can
        # exceed the statement timeout); halves are filled where missing
        check = []
    elif args.mode == "backfill" or args.verify_all:
        check = [d for d in all_days if d in stored]
    else:
        # recent days, plus EVERY day stored as empty (cheap): catches data filled into earlier empty dates
        check = [d for d in all_days if d in stored and (d >= recheck_from or stored[d][0] == 0)]
    current = {}
    for i in range(0, len(check), 400):
        current.update(repo.day_fingerprints(m.machine_id, check[i:i + 400]))
    todo = [d for d in all_days if d not in stored or (d in current and tuple(stored[d]) != tuple(current[d]))]
    log(f"  {len(all_days)} closed day(s) {first}..{last}; {len(todo)} to compute "
        f"({len([d for d in todo if d in stored])} changed since aggregation)")
    computed, started = 0, time.perf_counter()
    whole_todo = [] if getattr(args, "halves_only", False) else todo
    for i in range(0, len(whole_todo), CHUNK_DAYS):
        chunk = todo[i:i + CHUNK_DAYS]
        try:
            repo.compute_days(m, chunk, key)
            computed += len(chunk)
        except Exception as exc:                       # keep going: the day stays 'failed' and is retried
            store.mark_failed(m.machine_id, chunk, key, describe_error(exc))
            log(f"  chunk {chunk[0]}..{chunk[-1]} failed: {describe_error(exc)}")
        rate = (time.perf_counter() - started) / max(1, i + len(chunk))
        log(f"  days {min(i + CHUNK_DAYS, len(whole_todo))}/{len(whole_todo)}  "
            f"eta {rate * (len(whole_todo) - i - len(chunk)) / 60:.1f} min")
    halves = 0 if getattr(args, "skip_halves", False) else aggregate_halves(repo, store, m, defs, args, all_days,
                                                                            set(todo), current, log)
    if getattr(args, "halves_only", False):
        return computed + halves, 0, "ok"
    if not getattr(args, "skip_halves", False):
        # the open day up to today's plant day start: periods ending there ('yesterday', 'last week') then read it
        # from mfgai_app instead of evaluating it live (stored only once final; see AggregatedRepository)
        cut = plant_day_cut(defs, last_closed + timedelta(days=1))
        if cut is not None:
            try:
                log(f"  open day: {repo.store_open_halves(m, cut)}")
            except Exception as exc:                   # requests evaluate it live meanwhile
                log(f"  open day failed: {describe_error(exc)}")
    shifts = 0
    if not args.skip_shifts:
        # Shifts read the changed days themselves, the previous day (a shift can end at next midnight) and
        # up to LOOKBACK_DAYS later days (FactoryDB's counter look-back); everything else is only filled if missing.
        affected = {d + timedelta(days=k) for d in todo for k in range(-1, LOOKBACK_DAYS + 1)}
        day_windows = [(d, resolve_shift_windows(defs, d)) for d in all_days]
        specs_all = production_screen.shift_specs(day_windows)
        stored_shifts = store.get_shifts(m.machine_id, [s["window"] for _, s in specs_all], repo._shift_key())
        # shifts stored as 'no history' are recomputed when their window has raw history now (back-filled data)
        empty = [s["window"] for _, s in specs_all
                 if not stored_shifts.get((s["window"].start, s["window"].end), (None, True))[1]]
        filled = set()
        for i in range(0, len(empty), 500):
            part = empty[i:i + 500]
            filled |= {(w.start, w.end) for w, e in zip(part, repo._inner.history_rows_exist_many(m.machine_id, part))
                       if e}
        if filled:
            log(f"  {len(filled)} shift(s) stored without history now have history")
        pending = [(k, s) for k, s in specs_all
                   if (s["window"].start, s["window"].end) not in stored_shifts or k[0] in affected
                   or (s["window"].start, s["window"].end) in filled]
        log(f"  {len(pending)} of {len(specs_all)} shift(s) to compute")
        step = production_screen.BATCH_DAYS * max(1, len(defs))
        for i in range(0, len(pending), step):
            specs = [s for _, s in pending[i:i + step]]
            try:
                rows = repo._inner.production_screen_rows_batch(m, specs)
                exists = repo._inner.history_rows_exist_many(m.machine_id, [s["window"] for s in specs])
                store.put_shifts(m.machine_id, list(zip([s["window"] for s in specs], rows, exists)),
                                 repo._shift_key())
                shifts += len(specs)
            except Exception as exc:                   # retried on the next run (not stored)
                log(f"  shifts from {pending[i][0][0]} failed: {describe_error(exc)}")
            log(f"  shifts {min(i + step, len(pending))}/{len(pending)}")
    return computed + halves, shifts, "ok"


# Incremental runs fill missing half-days only this far back; older history is filled by --mode backfill.
HALVES_INCREMENTAL_DAYS = 62


def plant_day_cut(defs, d: date):
    """Time of day the plant (production) day d starts - its first shift's start - or None when it starts at
    midnight or on another date (whole-day bundles already cover those windows)."""
    try:
        start = resolve_shift_windows(defs, d)[0].start
    except Exception:                                   # no/invalid shift configuration: whole days only
        return None
    if start.date() != d:
        return None
    t = start.time()
    return None if t == datetime_time(0) or t.microsecond else t


def aggregate_halves(repo, store, m, defs, args, all_days, changed, current, log) -> int:
    """Store the half-day bundles plant-day windows need, so a period such as 'last week' (Mon 07:00 .. next Mon
    07:00) is read entirely from mfgai_app: day d is split at the start of plant day d (its 'pm' half opens a
    window) and at the start of plant day d-1 (its 'am' half closes the previous plant day)."""
    needed: dict = {}                                   # cut -> days that need that cut
    for d in all_days:
        for cut in {plant_day_cut(defs, d), plant_day_cut(defs, d - timedelta(days=1))}:
            if cut is not None:
                needed.setdefault(cut, []).append(d)
    if not needed:
        return 0
    if args.mode != "backfill" and not getattr(args, "halves_only", False):
        horizon = all_days[-1] - timedelta(days=HALVES_INCREMENTAL_DAYS - 1)
    else:
        horizon = None
    total = 0
    for cut, days in needed.items():
        stored_am = store.fingerprints(m.machine_id, repo._half_key(m, "am", cut))
        stored_pm = store.fingerprints(m.machine_id, repo._half_key(m, "pm", cut))
        def missing(d):
            return d not in stored_am or d not in stored_pm

        def changed_since(d):                           # late/back-filled raw rows since the halves were stored
            return d in current and any(d in s and tuple(s[d]) != tuple(current[d]) for s in (stored_am, stored_pm))

        todo = [d for d in days
                if (missing(d) and (horizon is None or d >= horizon)) or d in changed or changed_since(d)]
        if not todo:
            continue
        log(f"  {len(todo)} half-day pair(s) to compute at {cut.strftime('%H:%M')}")
        started = time.perf_counter()
        step = max(1, getattr(args, "chunk_days", None) or CHUNK_DAYS)
        for i in range(0, len(todo), step):
            chunk = todo[i:i + step]
            try:
                repo.compute_halves(m, chunk, cut)
                total += len(chunk)
            except Exception as exc:                   # not stored: retried on the next run, live meanwhile
                log(f"  half-days {chunk[0]}..{chunk[-1]} failed: {describe_error(exc)}")
            rate = (time.perf_counter() - started) / max(1, i + len(chunk))
            log(f"  half-days {min(i + step, len(todo))}/{len(todo)}  "
                f"eta {rate * (len(todo) - i - len(chunk)) / 60:.1f} min")
    return total


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=("backfill", "incremental"), default="incremental")
    ap.add_argument("--machine", action="append", default=[], help="limit to these machine ids (default: fleet)")
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--recheck-days", type=int, default=7, help="incremental: recently closed days re-verified")
    ap.add_argument("--verify-all", action="store_true", help="incremental: re-verify every stored day")
    ap.add_argument("--verify-all-every-days", type=int, default=0,
                    help="incremental: also run --verify-all when the last successful full check is this many "
                         "days old and the run starts between 00:00 and 05:59 (default 0 = never)")
    ap.add_argument("--wait-for-db", type=int, default=300,
                    help="seconds to keep retrying while the databases are not ready (default 300)")
    ap.add_argument("--skip-shifts", action="store_true")
    ap.add_argument("--skip-halves", action="store_true", help="do not store plant-day half-day bundles")
    ap.add_argument("--halves-only", action="store_true",
                    help="only fill plant-day half-day bundles (whole days must already be stored); "
                         "covers the whole history in any mode")
    ap.add_argument("--chunk-days", type=int, default=10,
                    help="half days per FactoryDB statement (default 10; smaller = shorter statements under load)")
    ap.add_argument("--workers", type=int, default=1,
                    help="machines aggregated in parallel, each with its own connections (default 1)")
    args = ap.parse_args(argv)
    load_dotenv(os.path.join(ROOT, ".env"))
    store = build_store_from_env()
    if store is None:
        print("MFGAI_APP_DSN (writable MFGAI role for mfgai_app) is not configured; nothing to do.")
        return 2
    repo = when_ready(lambda: AggregatedRepository(build_repository_from_env(), store, on_demand_days=10 ** 9),
                      args.wait_for_db)
    defs = shifts_from_rows(repo.shift_rows())
    machines = [m for m in repo.list_machines() if not args.machine or m.machine_id in args.machine]
    if not when_ready(store.try_job_lock, args.wait_for_db):
        print("Another aggregation run is in progress; exiting (it will cover the same work).")
        return 0
    closed = store.abandon_dead_runs()
    if closed:
        print(f"Marked {closed} earlier run(s) that ended without finishing as failed (abandoned).")
    now = datetime.now().astimezone()
    if (args.mode == "incremental" and not args.verify_all and full_verify_due(None, now, args.verify_all_every_days)
            and full_verify_due(store.last_full_verify(), now, args.verify_all_every_days)):
        args.verify_all = True
        print(f"Last full check is older than {args.verify_all_every_days} day(s): re-checking every stored day.")
    run_id = store.start_run(args.mode)
    counts = {"machines_total": len(machines), "machines_ok": 0, "machines_failed": 0,
              "days_computed": 0, "shifts_computed": 0}
    detail = {}
    lock = threading.Lock()

    def run_one(m, w_repo, w_store, log):
        log(f"{m.machine_id} ({m.machine_name})")
        try:
            days, shifts, status = aggregate_machine(w_repo, w_store, m, defs, args, log)
            with lock:
                counts["machines_ok"] += 1
                counts["days_computed"] += days
                counts["shifts_computed"] += shifts
                detail[m.machine_id] = status
            log(f"  -> {status}: {days} day(s), {shifts} shift(s)")
        except Exception as exc:                       # one machine never stops the fleet
            with lock:
                counts["machines_failed"] += 1
                detail[m.machine_id] = "failed: " + describe_error(exc)
            log(f"  -> FAILED: {describe_error(exc)}")
            traceback.print_exc(limit=1)

    if args.workers <= 1 or len(machines) <= 1:
        for m in machines:
            run_one(m, repo, store, lambda s: print(s, flush=True))
    else:
        # Each worker owns its own FactoryDB and mfgai_app connections; this process keeps the job lock.
        local = threading.local()

        def worker(m):
            if not hasattr(local, "pair"):
                w_store = build_store_from_env()
                local.pair = (AggregatedRepository(build_repository_from_env(), w_store, on_demand_days=10 ** 9),
                              w_store)
            tag = m.machine_name
            run_one(m, local.pair[0], local.pair[1], lambda s: print(f"[{tag}] {s.strip()}", flush=True))

        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(worker, machines))
    status = "succeeded" if not counts["machines_failed"] else ("failed" if not counts["machines_ok"] else "partial")
    if args.verify_all and args.mode == "incremental" and not args.machine and not args.start and not args.end:
        detail[store.FULL_VERIFY_MARK] = True        # read by last_full_verify (fleet-wide full checks only)
    store.finish_run(run_id, status, counts, detail)
    print(f"run {run_id}: {status} {counts}")
    return 0 if status == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
