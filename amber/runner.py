"""Run a whole scenario in-process. Crashes (SimulatedCrash) and planned stops are handled by
throwing the Engine away and building a new one from disk, exactly as a new process would."""
from __future__ import annotations

from pathlib import Path

from .engine import Engine, SimulatedCrash, init_run
from .llm import LLM


def run_scenario(scenario: Path, run_dir: Path, *, safe: bool = True, fault: dict | None = None,
                 llm: LLM | None = None, auto_decide: bool = True, quiet: bool = True) -> Engine:
    init_run(scenario, run_dir)
    llm = llm or LLM()
    eng = Engine(run_dir, llm=llm, safe=safe, fault=fault)
    crashes = 0
    while True:
        ev = eng.next_event()
        if ev is None:
            break
        if ev["type"] == "human_decision" and not auto_decide:
            break
        try:
            eng.handle(ev)
        except SimulatedCrash:
            crashes += 1
            eng = Engine(run_dir, llm=llm, safe=safe)       # "new process": state rebuilt from disk
            eng.execute_ready()
            continue
        if ev["type"] == "planned_stop":
            eng.shutdown()
            eng = Engine(run_dir, llm=llm, safe=safe)
            eng.execute_ready()
        if not quiet:
            print(ev["at"], ev["type"])
    eng.shutdown("Event stream finished")
    eng.crashes = crashes
    return eng
