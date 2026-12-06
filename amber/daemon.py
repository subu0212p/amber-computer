"""Always-on agent process. Pulls events from the durable queue and handles them.
With --manual it waits for "advance" tokens (sent by the dashboard / demo driver) so a human can
step through days; otherwise it runs at --pace seconds per event. Fault injection in the event
stream kills this process for real (os._exit), and a fresh `amber agent` resumes from disk."""
from __future__ import annotations

import time
from pathlib import Path

from .engine import Engine
from .llm import LLM


def run_daemon(run_dir: Path, manual: bool = False, pace: float = 1.0, interactive: bool = False):
    eng = Engine(run_dir, llm=LLM(), crash_mode="exit")
    eng.execute_ready()                       # finish anything reconciled during recovery
    print(f"[amber] agent up (pid ok) on {run_dir}; provider={eng.llm.provider}", flush=True)
    while True:
        ev = eng.next_event()
        if ev is None:
            print("[amber] event stream finished", flush=True)
            eng.shutdown("Event stream finished")
            return
        if manual:
            while True:
                budget = eng.st.get("advance_budget", 0)
                if budget > 0:
                    eng.st.begin()
                    eng.st.set("advance_budget", eng.st.get("advance_budget", 0) - 1)
                    eng.st.commit()
                    break
                time.sleep(0.15)
                eng.execute_ready_if_decided()
        else:
            t_end = time.time() + pace
            while time.time() < t_end:
                time.sleep(0.15)
                eng.execute_ready_if_decided()
        if interactive and ev["type"] == "human_decision":
            eng.st.begin()
            eng.st.db.execute("UPDATE events SET status='done', note='PM decides in the dashboard' WHERE event_id=?", (ev["event_id"],))
            eng.st.commit()
            continue
        eng.handle(ev)
        print(f"[amber] {ev['at']} {ev['type']}", flush=True)
        if ev["type"] == "planned_stop":
            eng.shutdown()
            print("[amber] planned stop", flush=True)
            return
