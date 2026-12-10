"""Concurrent-user test: N users ask a set of questions at the same time, in one process, through the same entry
point as the chat UI (llm.ambiguity.process_query_for_user). Streamlit serves its browser sessions the same way:
threads in one process sharing one FactoryDB service.

Run from src/:
    python scripts/load_test/concurrent_users.py --users 3 --out ../load_test_u3.json
    python scripts/load_test/concurrent_users.py --users 5 --out ../load_test_u5.json --questions my_questions.json

Each user has its own user id (<prefix>-<n>) and starts at a different question, so different questions run at the
same time. Users ids must be allowed to see the machines asked about: use real FactoryDB user ids, or run locally with
MFGAI_AUTH_MODE=development and MFGAI_ENV=development (every enabled machine; never in production).

Measured: each answer's time and errors, LLM provider successes and failures (HTTP 429 = rate limited), MFGAI's
extra FactoryDB connections (pg_stat_activity sampled every 0.5 s on a separate connection) and a fingerprint of each
answer's data, to compare runs. Results go to --out (keep it outside the repository); a summary is printed.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SRC))
os.chdir(SRC)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(SRC / ".env")

import psycopg2  # noqa: E402

from backend.authorization import get_authorized_machine_ids  # noqa: E402
from llm import providers  # noqa: E402
from llm.ambiguity import process_query_for_user  # noqa: E402

DEFAULT_QUESTIONS = Path(__file__).with_name("questions.json")


def _fingerprint(raw):
    try:
        return hashlib.md5(json.dumps(raw, sort_keys=True, default=str).encode()).hexdigest()[:10]
    except (TypeError, ValueError):
        return None


class ConnectionSampler:
    """Counts FactoryDB connections opened after the start (MFGAI's), every ``interval`` seconds."""

    def __init__(self, dsn, interval=0.5):
        self.conn = psycopg2.connect(dsn, connect_timeout=10)
        self.conn.autocommit = True
        with self.conn.cursor() as cur:
            cur.execute("select pg_backend_pid()")
            self.own_pid = cur.fetchone()[0]
            cur.execute("select pid from pg_stat_activity where datname is not null")
            self.baseline = {r[0] for r in cur.fetchall()}
        self.interval, self.samples, self._stop = interval, [], threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            with self.conn.cursor() as cur:
                cur.execute("select pid, state from pg_stat_activity where datname is not null and pid <> %s",
                            (self.own_pid,))
                rows = cur.fetchall()
            new = [r for r in rows if r[0] not in self.baseline]
            self.samples.append({"new": len(new), "active": sum(1 for r in new if r[1] == "active"),
                                 "total": len(rows)})
            self._stop.wait(self.interval)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join()
        self.conn.close()

    def peak(self, key):
        return max((s[key] for s in self.samples), default=0)


def run_user(k, questions, prefix, t0):
    user_id = f"{prefix}-{k}"
    order = questions[k % len(questions):] + questions[:k % len(questions)]
    records = []
    for question in order:
        started = time.perf_counter()
        try:
            with contextlib.redirect_stdout(io.StringIO()):   # the pipeline's own progress prints
                result = process_query_for_user(question, user_id)
            error = None
        except Exception as exc:  # noqa: BLE001 - any failure is a test result
            result, error = {}, f"{type(exc).__name__}: {exc}"
        seconds = time.perf_counter() - started
        # answered = a data function ran and returned a reply without asking for more details; a refusal (no machine
        # access) or a follow-up question is not an answer, even though it is not an exception
        answered = bool(error is None and result.get("function_name") and not result.get("needs_params")
                        and result.get("reply"))
        records.append({"user": k, "question": question, "start_s": round(started - t0, 2),
                        "seconds": round(seconds, 2), "error": error, "answered": answered,
                        "function": result.get("function_name"),
                        "data_fingerprint": _fingerprint(result.get("raw_data")),
                        "reply_start": (result.get("reply") or "")[:160]})
        status = ("ERROR " + error) if error else (result.get("function_name") if answered else
                                                  "NOT ANSWERED: " + (result.get("reply") or "")[:80].replace("\n", " "))
        print(f"user {k} {seconds:6.1f}s {question[:60]:60} {status}", file=sys.__stdout__, flush=True)
    return records


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--users", type=int, default=3, help="users asking at the same time (default 3)")
    ap.add_argument("--questions", type=Path, default=DEFAULT_QUESTIONS, help="JSON list of questions")
    ap.add_argument("--out", type=Path, required=True, help="result JSON (keep it outside the repository)")
    ap.add_argument("--user-prefix", default="loadtest", help="user ids are <prefix>-0, <prefix>-1, ...")
    args = ap.parse_args()

    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    blocked = [f"{args.user_prefix}-{k}" for k in range(args.users)
               if not get_authorized_machine_ids(f"{args.user_prefix}-{k}")]
    if blocked:
        sys.exit(f"Stopped: these user ids may not see any machine, so every question would be refused: "
                 f"{', '.join(blocked)}.\nUse real FactoryDB user ids (--user-prefix), or for a local test set "
                 f"MFGAI_AUTH_MODE=development and MFGAI_ENV=development in this window first.")
    sampler = ConnectionSampler(os.environ["MFGAI_FACTORY_DSN"])
    providers.reset_provider_stats()
    sampler.start()
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.users) as pool:
        results = [r for recs in pool.map(lambda k: run_user(k, questions, args.user_prefix, t0), range(args.users))
                   for r in recs]
    wall = time.perf_counter() - t0
    sampler.stop()

    secs = sorted(r["seconds"] for r in results)
    pct = lambda p: secs[min(len(secs) - 1, int(round(p * (len(secs) - 1))))]  # noqa: E731
    stats = providers.get_provider_stats()
    summary = {
        "users": args.users, "questions": len(results), "wall_seconds": round(wall, 1),
        "median_s": pct(0.5), "p90_s": pct(0.9), "max_s": secs[-1],
        "errors": sum(1 for r in results if r["error"]),
        "not_answered": sum(1 for r in results if not r["error"] and not r["answered"]),
        "peak_mfgai_db_connections": sampler.peak("new"),
        "peak_mfgai_db_connections_active": sampler.peak("active"),
        "peak_server_db_connections": sampler.peak("total"),
        "server_db_connections_before": len(sampler.baseline),
        "llm_calls": {name: {"requests": s["request_count"], "failed": s["failure_count"]} for name, s in stats.items()},
    }
    args.out.write_text(json.dumps({"summary": summary, "results": results}, indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary, indent=1), file=sys.__stdout__)


if __name__ == "__main__":
    main()
