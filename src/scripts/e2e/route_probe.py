"""Which questions reach the LLM classifier/router, and what the router picks (routing only; no analysis runs).

    python scripts/e2e/route_probe.py QUESTIONS.json OUT.json --tripwire     # no LLM call at all
    python scripts/e2e/route_probe.py QUESTIONS.json OUT.json --reference    # real Groq for Classifier/Router only

The real pipeline (llm.ambiguity.process_query_for_user, development identity) runs up to the backend call: the
backend (execute_tool) returns an empty success and every other LLM call (answer wording, conversation) returns a
stub, so DigiFAC analyses and Groq wording calls are never made. --tripwire records each Classifier/Router call and
refuses it (the question then ends in an error, which is expected: only "reached the LLM" matters there).
"""
import argparse, contextlib, io, json, os, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
from dotenv import load_dotenv  # noqa: E402
load_dotenv(ROOT / ".env")
os.environ.setdefault("COSMOS_ENV", "development")
os.environ.setdefault("COSMOS_AUTH_MODE", "development")
os.environ["COSMOS_ANSWER_REUSE"] = "0"

ROUTING = {"Classifier", "Router"}


class WouldCallLLM(RuntimeError):
    pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("questions"); ap.add_argument("out")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tripwire", action="store_true"); mode.add_argument("--reference", action="store_true")
    ap.add_argument("--ids", default="")
    ap.add_argument("--pause", type=float, default=4.0, help="--reference: seconds between Groq calls")
    ap.add_argument("--user", default=os.environ.get("COSMOS_DEV_USERNAME", "cosmos-dev"))
    a = ap.parse_args()

    from llm.ambiguity import process_query_for_user
    from dashboard.chat_context import result_context_for_response
    import llm.assistant as assistant

    calls = []
    real = {}

    def make_stub(module_name, original):
        def stub(prompt, *args, label=None, **kwargs):
            calls.append(label)
            if label in ROUTING:
                if a.tripwire:
                    raise WouldCallLLM(label)
                time.sleep(a.pause)
                return original(prompt, *args, label=label, **kwargs)
            return "OK"
        return stub

    for name, module in list(sys.modules.items()):
        if (name.startswith("llm.") or name.startswith("analytics.")) and callable(getattr(module, "ask_llm", None)):
            real[name] = module.ask_llm
            module.ask_llm = make_stub(name, module.ask_llm)
    def fake_backend(function_name, args, user_id=None):
        # a ranking needs a first machine for follow-ups such as "show its rejection" (the first machine of its scope)
        if function_name == "rank_machines_by_metric" and (args or {}).get("machine_ids"):
            return {"status": "success", "data": {"ranking": [{"machine_id": args["machine_ids"][0]}]}}
        return {"status": "success", "data": {}}
    assistant.execute_tool = fake_backend
    assistant.generate_response = lambda *x, **k: ("(answer not generated: routing probe)", [])

    qs = json.loads(Path(a.questions).read_text(encoding="utf-8"))
    if a.ids:
        want = set(a.ids.split(","))
        qs = [q for q in qs if q["id"] in want]
    convs, out = {}, []
    for q in qs:
        conv = convs.setdefault(q.get("conversation") or q["id"], {"history": [], "pending": None})
        calls.clear()
        buf = io.StringIO()
        t = time.perf_counter()
        try:
            with contextlib.redirect_stdout(buf):
                r = process_query_for_user(q["question"], a.user, chat_history=list(conv["history"]),
                                           pending_state=conv["pending"])
            err = None
        except Exception as exc:
            r, err = {}, f"{type(exc).__name__}: {exc}"
        r = r or {}
        stored = (result_context_for_response(r) if r.get("error") else
                  None if r.get("needs_params") or not r.get("function_name") else r)
        conv["history"] += [{"role": "user", "content": q["question"]},
                            {"role": "assistant", "content": r.get("reply", ""), "result": stored}]
        conv["pending"] = r.get("pending_state")
        rec = {"id": q["id"], "question": q["question"], "conversation": q.get("conversation"),
               "reached_llm": [c for c in calls if c in ROUTING], "other_llm": [c for c in calls if c not in ROUTING],
               "function_name": r.get("function_name"), "arguments": r.get("arguments"),
               "intent": r.get("intent"), "needs_params": r.get("needs_params"),
               "reply": (r.get("reply") or "")[:300], "exception": err, "seconds": round(time.perf_counter() - t, 2)}
        out.append(rec)
        flag = "LLM " + "+".join(rec["reached_llm"]) if rec["reached_llm"] else "rules"
        print(f"{q['id']:6} {flag:22} fn={rec['function_name']} args={json.dumps(rec['arguments'], default=str)[:140]}",
              flush=True)
        Path(a.out).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    n = sum(1 for r in out if r["reached_llm"])
    print(f"\n{n} of {len(out)} questions reached the LLM classifier/router")


if __name__ == "__main__":
    main()
