"""Run natural-language questions through the REAL MFGAI pipeline against the configured FactoryDB DB.

Uses the same entry point as the Streamlit app (llm.ambiguity.process_query_for_user), the .env DSN
(read-only session enforced by factory_data.factory) and the configured LLM provider. Nothing is mocked.

    python scripts/e2e/run_question_bank.py scripts/e2e/questions.json out.json [--ids Q01,Q02]

questions.json: [{"id": "Q01", "question": "...", "conversation": "c1"(optional)}]
Questions sharing a "conversation" run in order with shared chat history / pending state.
"""
import json, os, sys, time, io, contextlib, argparse, logging
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from llm.ambiguity import process_query_for_user  # noqa: E402
from dashboard.chat_context import result_context_for_response  # noqa: E402

def _summarise(raw):
    if not isinstance(raw, dict):
        return None
    keep = {}
    for k in ("state", "status", "reason_code", "message", "warnings", "coverage", "data_coverage",
              "requested_range", "actual_coverage", "machine_ids"):
        if k in raw:
            keep[k] = raw[k]
    data = raw.get("data") if "data" in raw else raw.get("result")
    s = json.dumps(data, default=str)
    keep["data_excerpt"] = s[:1500]
    return keep

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("questions"); ap.add_argument("out"); ap.add_argument("--ids", default="")
    ap.add_argument("--user", default=os.environ.get("MFGAI_DEV_USERNAME", "mfgai-dev"))
    a = ap.parse_args()
    qs = json.loads(Path(a.questions).read_text(encoding="utf-8"))
    if a.ids:
        want = set(a.ids.split(","))
        qs = [q for q in qs if q["id"] in want]
    convs = {}
    results = []
    for q in qs:
        conv = convs.setdefault(q.get("conversation") or q["id"], {"history": [], "pending": None})
        buf = io.StringIO()
        t = time.perf_counter()
        try:
            with contextlib.redirect_stdout(buf):
                r = process_query_for_user(q["question"], a.user, chat_history=list(conv["history"]),
                                           pending_state=conv["pending"])
            err = None
        except Exception as exc:  # recorded, never hidden
            r, err = {}, f"{type(exc).__name__}: {exc}"
        dt = time.perf_counter() - t
        # Same history entries as dashboard/app.py stores after each turn.
        if r.get("error"):
            stored = result_context_for_response(r)
        elif r.get("needs_params") or not r.get("function_name"):
            stored = None
        else:
            stored = r
        conv["history"] += [{"role": "user", "content": q["question"]},
                            {"role": "assistant", "content": r.get("reply", ""), "result": stored}]
        conv["pending"] = r.get("pending_state")
        timing = [l for l in buf.getvalue().splitlines() if "[TIMING]" in l]
        rec = {"id": q["id"], "question": q["question"], "seconds": round(dt, 2), "exception": err,
               "function_name": r.get("function_name"), "arguments": r.get("arguments"),
               "needs_params": r.get("needs_params"), "error": r.get("error"),
               "reply": r.get("reply"), "raw": _summarise(r.get("raw_data")), "timing": timing}
        results.append(rec)
        print(f"{q['id']} {dt:6.1f}s fn={rec['function_name']} args={json.dumps(rec['arguments'], default=str)[:160]}\n"
              f"    -> {str(rec['reply'])[:400]!r}", flush=True)
        Path(a.out).write_text(json.dumps(results, indent=1, default=str), encoding="utf-8")

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    main()
