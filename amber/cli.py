"""amber - command line for Amber Computer.

  amber run        --run runs/demo                 # whole scenario in one go, prints the report
  amber init       --run runs/demo                 # create a run (state + world copy + event queue)
  amber agent      --run runs/demo [--manual]      # always-on agent process (crash-able, resumable)
  amber advance    --run runs/demo [-n 1]          # let a --manual agent handle the next n events
  amber status     --run runs/demo                 # JSON snapshot: risk, actions, handoffs, cost
  amber approve    --run runs/demo escalate:S-001  # human approval (reject with `amber reject`)
  amber log        --run runs/demo                 # step log
  amber dashboard  --run runs/demo                 # web UI on http://localhost:8765
  amber mcp        --run runs/mcp                  # MCP server on stdio
  amber eval                                       # crash-injection + accuracy evaluation
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCENARIO = ROOT / "data" / "helios_dc2"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="amber", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "init", "agent", "advance", "status", "approve", "reject", "log", "dashboard", "mcp", "eval", "report"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("--run", default="runs/demo")
    ap.add_argument("--scenario", default=str(DEFAULT_SCENARIO))
    ap.add_argument("--manual", action="store_true")
    ap.add_argument("--interactive", action="store_true", help="human decisions come from the dashboard, not the scenario file")
    ap.add_argument("--pace", type=float, default=1.0)
    ap.add_argument("-n", type=int, default=1)
    ap.add_argument("--by", default="pm@helios-gc.example")
    ap.add_argument("--note", default="")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--unsafe", action="store_true", help="disable ledger reconciliation (baseline for eval)")
    a = ap.parse_args(argv)
    run = Path(a.run)

    if a.cmd == "run":
        from .runner import run_scenario
        eng = run_scenario(Path(a.scenario), run, safe=not a.unsafe)
        print((run / "reports" / "final.md").read_text())
        print(f"emails sent: {len(eng.mail.outbox())}   step log: {run / 'step_log.jsonl'}")
    elif a.cmd == "init":
        from .engine import init_run
        init_run(Path(a.scenario), run)
        print(f"initialised {run}")
    elif a.cmd == "agent":
        from .daemon import run_daemon
        if not (run / "state.db").exists():
            from .engine import init_run
            init_run(Path(a.scenario), run)
        run_daemon(run, manual=a.manual, pace=a.pace, interactive=a.interactive)
    elif a.cmd == "advance":
        from .store import Store
        st = Store(run / "state.db")
        st.begin(); st.set("advance_budget", st.get("advance_budget", 0) + a.n); st.commit()
    elif a.cmd in ("approve", "reject"):
        from .engine import record_decision
        from .store import Store
        print(record_decision(Store(run / "state.db"), a.key, "approve" if a.cmd == "approve" else "reject", a.by, a.note))
    elif a.cmd in ("status", "report"):
        from .views import snapshot_readonly
        print(json.dumps(snapshot_readonly(run), indent=2, default=str))
    elif a.cmd == "log":
        print((run / "step_log.jsonl").read_text())
    elif a.cmd == "dashboard":
        import uvicorn
        from .dashboard.server import make_app
        uvicorn.run(make_app(run), host="127.0.0.1", port=a.port, log_level="warning")
    elif a.cmd == "mcp":
        from .mcp_server import serve
        serve(run, Path(a.scenario))
    elif a.cmd == "eval":
        sys.path.insert(0, str(ROOT))
        from eval.run_eval import main as ev
        ev()


if __name__ == "__main__":
    main()
