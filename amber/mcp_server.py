"""MCP server so Amber (or any MCP client: Claude Desktop, Claude Code, Cursor) can drive
Amber Computer. Every tool returns structured JSON with citations and confidence.

Lifecycle for a caller:
  start_job(job)            -> plan + authority + first actions
  ingest_event(event)       -> push a real event (email, upload, schedule change, outage) and handle it
  advance(n)                -> handle the next n queued events (scenario replay)
  list_pending_approvals()  -> what needs a human, with reasons and sources
  decide(action_key, ...)   -> approve / reject; approved actions run exactly once
  get_status() / get_report() / get_log()
  restart()                 -> drop the in-memory agent and resume from disk (shows durability)
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

from .engine import Engine, SimulatedCrash, init_run, record_decision
from .llm import LLM
from .views import snapshot_readonly


def build(run: Path, scenario: Path) -> MCPServer:
    state = {"eng": None}
    srv = MCPServer("amber-computer", instructions=__doc__)

    def eng() -> Engine:
        if state["eng"] is None:
            if not (run / "state.db").exists():
                init_run(scenario, run)
            state["eng"] = Engine(run, llm=LLM())
        return state["eng"]

    def handled(ev) -> dict:
        e = eng()
        before = e.st.db.execute("SELECT COALESCE(MAX(seq),0) FROM log").fetchone()[0]
        try:
            e.handle(ev)
        except SimulatedCrash:
            state["eng"] = None
            e = eng()
            e.execute_ready()
        if ev["type"] == "planned_stop":
            e.shutdown()
            state["eng"] = None
            e = eng()
        rows = e.st.db.execute("SELECT at, kind, message FROM log WHERE seq > ? ORDER BY seq", (before,)).fetchall()
        return {"event": ev["event_id"], "type": ev["type"], "steps": [dict(r) for r in rows]}

    @srv.tool()
    def start_job(job: str, assigned_by: str = "pm@helios-gc.example", fresh: bool = True) -> dict:
        """Start a plain-English job on the Helios DC-2 workspace. Returns the plan, the authority the job grants,
        and the actions taken or proposed for approval."""
        init_run(scenario, run, fresh=fresh)
        state["eng"] = None
        e = eng()
        first = e.next_event()
        if first and first["type"] == "job_assigned":
            first["payload"]["job"] = job
            first["payload"]["assigned_by"] = assigned_by
            e.st.db.execute("UPDATE events SET payload=? WHERE event_id=?", (json.dumps(first["payload"]), first["event_id"]))
            out = handled(first)
        else:
            out = {}
        s = snapshot_readonly(run)
        return {"job": s["job"], "plan": s["plan"], "steps": out.get("steps", []),
                "pending_approvals": [a["key"] for a in s["actions"] if a["status"] == "awaiting_approval"]}

    @srv.tool()
    def advance(n: int = 1) -> dict:
        """Handle the next n queued events (the scenario's simulated days). Returns the step log for each."""
        out = []
        for _ in range(max(1, min(n, 50))):
            ev = eng().next_event()
            if not ev:
                break
            out.append(handled(ev))
        return {"handled": out, "remaining": eng().st.db.execute("SELECT COUNT(*) FROM events WHERE status='pending'").fetchone()[0]}

    @srv.tool()
    def ingest_event(type: str, at: str, payload: dict) -> dict:
        """Push a real event and handle it now. type: email_received | document_uploaded | schedule_update |
        tool_outage | tool_restored | human_decision | day_start | end_of_window. `at` is ISO time (YYYY-MM-DDTHH:MM).
        Emails are deduplicated by message_id, so redelivery is safe."""
        ev = {"event_id": f"X{uuid.uuid4().hex[:8]}", "at": at, "type": type, "payload": payload}
        e = eng()
        e.st.db.execute("INSERT INTO events(event_id,at,type,payload) VALUES(?,?,?,?)", (ev["event_id"], at, type, json.dumps(payload)))
        return handled(ev)

    @srv.tool()
    def get_status() -> dict:
        """Ranked schedule risk (P50-P90 days) per submittal with sources and confidence, plus plan and process state."""
        s = snapshot_readonly(run)
        return {k: s[k] for k in ("clock", "process", "job", "plan", "items", "handoffs", "duplicates_sent")}

    @srv.tool()
    def list_pending_approvals() -> list[dict]:
        """Actions waiting for a human, with the full draft, recipients, reason, sources and confidence."""
        s = snapshot_readonly(run)
        return [{k: a[k] for k in ("key", "reason", "payload", "citations", "confidence", "created_at")}
                for a in s["actions"] if a["status"] == "awaiting_approval"]

    @srv.tool()
    def decide(action_key: str, decision: str, by: str, note: str = "") -> dict:
        """Approve or reject a pending action (decision = approve | reject). Approved actions are executed once."""
        msg = record_decision(eng().st, action_key, decision, by, note)
        eng().execute_ready()
        return {"result": msg, "action": eng().st.action(action_key)}

    @srv.tool()
    def get_report() -> dict:
        """Cited status report: ranked risk, actions sent / pending / rejected / cancelled, human handoffs, model cost."""
        return eng().snapshot()

    @srv.tool()
    def get_log(last: int = 50) -> list[dict]:
        """The last N entries of the step log (every event, decision, tool call, retry and reconciliation)."""
        rows = eng().st.db.execute("SELECT seq, at, kind, message FROM log ORDER BY seq DESC LIMIT ?", (last,)).fetchall()
        return [dict(r) for r in reversed(rows)]

    @srv.tool()
    def restart() -> dict:
        """Throw away the in-memory agent and resume from durable state, as after a crash or deploy."""
        state["eng"] = None
        e = eng()
        e.execute_ready()
        rows = e.st.db.execute("SELECT at, kind, message FROM log WHERE kind IN ('recovery','reconcile') ORDER BY seq DESC LIMIT 5").fetchall()
        return {"resumed": True, "recovery_log": [dict(r) for r in rows]}

    return srv


def serve(run: Path, scenario: Path):
    run.parent.mkdir(parents=True, exist_ok=True)
    build(Path(run).resolve(), Path(scenario).resolve()).run("stdio")
