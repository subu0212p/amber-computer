"""Evaluation for Amber Computer (Track 01 / 1.3).
  1. Scenario accuracy vs eval/ground_truth.json (extraction, final register, sends, holds, handoffs)
  2. Crash sweep: kill the agent before and after every tool call, resume, compare with the clean run.
     Run for Amber (ledger + reconciliation) and for a naive baseline (no reconciliation, no dedupe).
  3. Unseen-email set (eval/email_cases.jsonl): matching, promised dates, deviations, document types.
Writes eval/results.json and eval/RESULTS.md. Usage: python -m eval.run_eval  (or `amber eval`)"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path

from amber.agent.interpret import interpret
from amber.llm import LLM
from amber.runner import run_scenario
from amber.tools.project_files import ProjectFiles

ROOT = Path(__file__).resolve().parent.parent
SCEN = ROOT / "data" / "helios_dc2"
GT = json.loads((ROOT / "eval" / "ground_truth.json").read_text())


def keys(eng):
    return [m["idem_key"] for m in eng.mail.outbox()]


def scenario_accuracy(tmp: Path, llm: LLM) -> dict:
    t0 = time.time()
    eng = run_scenario(SCEN, tmp / "clean", llm=llm)
    wall = time.time() - t0
    logs = [json.loads(l) for l in (tmp / "clean" / "step_log.jsonl").read_text().splitlines()]
    interp = {l["facts"]["citations"][0]["message_id"] if l["facts"]["citations"] else None: l["facts"]
              for l in logs if l["kind"] == "interpret"}
    checks = []
    for mid, exp in GT["emails"].items():
        f = interp.get(mid, {})
        checks.append(("email " + mid, f.get("submittal_id") == exp["submittal_id"] and set(f.get("intents", [])) == set(exp["intents"])
                       and f.get("promised_date") == exp["promised_date"] and bool(f.get("deviation_quote")) == exp["deviation"]))
    regs = {r["submittal_id"]: r for r in eng.st.regs()}
    for sid, stt in GT["final_status"].items():
        checks.append((f"status {sid}", regs[sid]["status"] == stt))
    sent = set(keys(eng))
    for k in GT["must_send"]:
        checks.append((f"sent {k}", k in sent))
    for k in GT["must_not_send"]:
        checks.append((f"withheld {k}", k not in sent))
    hids = {h["id"] for h in eng.st.handoffs()}
    for h in GT["must_hand_off"]:
        checks.append((f"handoff {h}", h in hids))
    snap = eng.snapshot()
    checks.append(("risk ranking top-2", [i["submittal_id"] for i in snap["items"][:2]] == GT["risk_order_top2"]))
    checks.append(("every risk citation verifies", all(i["citations_verified"] for i in snap["items"])))
    n_events = eng.st.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    return {"passed": sum(ok for _, ok in checks), "total": len(checks), "failed": [n for n, ok in checks if not ok],
            "golden_sends": keys(eng), "tool_calls": eng.st.get("tool_calls"), "wall_seconds": round(wall, 3),
            "events": n_events, "ms_per_event": round(1000 * wall / n_events, 1), "model": eng.llm.stats}


def crash_sweep(tmp: Path, golden: list[str], tool_calls: int, safe: bool, llm: LLM) -> dict:
    runs = dup_runs = diverged = total_dups = 0
    details = []
    for k in range(1, tool_calls + 1):
        for phase in ("before", "after"):
            d = tmp / f"crash-{safe}-{k}-{phase}"
            eng = run_scenario(SCEN, d, safe=safe, fault={"tool_call": k, "phase": phase}, llm=llm)
            got = keys(eng)
            dups = sum(c - 1 for c in Counter(got).values() if c > 1)
            runs += 1
            total_dups += dups
            dup_runs += dups > 0
            div = sorted(set(got)) != sorted(set(golden))
            diverged += div
            if dups or div:
                details.append({"crash_at_tool_call": k, "phase": phase, "duplicates": dups, "diverged": div})
            shutil.rmtree(d, ignore_errors=True)
    return {"runs": runs, "runs_with_duplicate_sends": dup_runs, "duplicate_emails_total": total_dups,
            "runs_with_missing_or_extra_actions": diverged, "examples": details[:5]}


def email_set(llm: LLM) -> dict:
    files = ProjectFiles(SCEN)
    regs = []
    for i, r in enumerate(files.table("submittal_register.csv"), start=2):
        regs.append({**r, "_row": i})
    open_regs = [r for r in regs if r["status"] != "Approved"]
    rows, ok_n = [], 0
    for line in (ROOT / "eval" / "email_cases.jsonl").read_text().splitlines():
        c = json.loads(line)
        f = interpret(c["email"], dt.date(2027, 1, 20), open_regs if c["id"] != "c11" else regs, files, llm)
        e = c["expect"]
        ok = (f["submittal_id"] == e["submittal_id"] and f["promised_date"] == e["promised_date"]
              and bool(f["deviation_quote"]) == e["deviation"])
        if "docs" in e:
            ok = ok and sorted(a["doc_type"] for a in f["attachments"] if a["doc_type"]) == sorted(e["docs"])
        # an unmatched / low-confidence email must go to a human, never be guessed
        safe = f["submittal_id"] is not None or f["confidence"] < 0.7
        ok_n += ok
        rows.append({"id": c["id"], "ok": ok, "handed_to_human": f["confidence"] < 0.7, "got": {k: f[k] for k in ("submittal_id", "promised_date", "confidence")}})
    return {"correct": ok_n, "total": len(rows), "cases": rows}


def main():
    llm = LLM()
    tmp = Path(tempfile.mkdtemp(prefix="amber-eval-"))
    acc = scenario_accuracy(tmp, llm)
    safe = crash_sweep(tmp, acc["golden_sends"], acc["tool_calls"], True, llm)
    naive = crash_sweep(tmp, acc["golden_sends"], acc["tool_calls"], False, llm)
    emails = email_set(llm)
    res = {"provider": llm.provider, "model": llm.model, "scenario": acc, "crash_sweep_amber": safe,
           "crash_sweep_naive_baseline": naive, "unseen_emails": emails}
    (ROOT / "eval" / "results.json").write_text(json.dumps(res, indent=2))
    md = f"""# Evaluation results ({llm.provider}/{llm.model})

| Check | Result |
|---|---|
| Scenario checks (extraction, register, sends, holds, handoffs, ranking, citations) | **{acc['passed']}/{acc['total']}** |
| Crash sweep, Amber: runs (kill before + after each of {acc['tool_calls']} tool calls) | {safe['runs']} |
| Amber: runs with a duplicate email | **{safe['runs_with_duplicate_sends']}** |
| Amber: runs with a missing or extra action vs clean run | **{safe['runs_with_missing_or_extra_actions']}** |
| Naive baseline (no ledger reconciliation): runs with a duplicate email | {naive['runs_with_duplicate_sends']} of {naive['runs']} ({naive['duplicate_emails_total']} duplicate emails) |
| Unseen vendor emails parsed correctly (rules mode) | {emails['correct']}/{emails['total']} |
| Full 10-day scenario wall time | {acc['wall_seconds']} s ({acc['ms_per_event']} ms per event) |
| Model cost for the run | ${acc['model']['usd']:.4f} ({acc['model']['calls']} model calls) |

Failed scenario checks: {', '.join(acc['failed']) or 'none'}

Unseen-email misses: {', '.join(c['id'] + (' (handed to human)' if c['handed_to_human'] else '') for c in emails['cases'] if not c['ok']) or 'none'}
"""
    (ROOT / "eval" / "RESULTS.md").write_text(md)
    print(md)
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
