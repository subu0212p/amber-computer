"""Read-only views over a run, safe to call while the agent process is running (or dead)."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .agent import risk
from .store import Store
from .tools.mailbox import Mailbox
from .tools.project_files import ProjectFiles


def _alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:  # zombie processes still answer kill(0); check /proc where available
        with open(f"/proc/{int(pid)}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def process_state(st: Store) -> str:
    ps = st.get("process_state")
    pending = st.db.execute("SELECT COUNT(*) FROM events WHERE status='pending'").fetchone()[0]
    if ps != "running" and pending == 0 and st.get("job_closed"):
        return "finished"
    alive = _alive(st.get("pid"))
    if ps == "running":
        return "running" if alive else "crashed"
    return "stopped"


def snapshot_readonly(run: Path) -> dict:
    run = Path(run)
    st = Store(run / "state.db")
    mail = Mailbox(run / "mailbox.db")
    files = ProjectFiles(run / "world")
    emails = {r["message_id"]: json.loads(r["raw"]) for r in mail.db.execute("SELECT * FROM inbox")}
    regs = {r["submittal_id"]: r for r in st.regs()}
    items = []
    for r in risk.rank(st.risks()):
        reg = regs.get(r["submittal_id"], {})
        items.append({**r, "status": reg.get("status"), "vendor": reg.get("vendor"), "promised_date": reg.get("promised_date"),
                      "promise_history": [p["date"] for p in reg.get("promise_history", [])],
                      "missing_docs": reg.get("missing_docs", []), "deviation": reg.get("deviation"),
                      "reminders_sent": reg.get("reminders_sent", 0), "escalation": reg.get("escalation"),
                      "history": reg.get("history", [])[-4:],
                      "citations_verified": all(files.verify_citation(c, emails) for c in r.get("citations", []))})
    acts = st.actions()
    outbox = mail.outbox()
    keys = [m["idem_key"] for m in outbox]
    return {
        "clock": st.get("clock"), "process": process_state(st), "advance_budget": st.get("advance_budget", 0), "job": st.get("job"), "plan": st.plan(),
        "items": items, "actions": acts, "outbox": outbox, "handoffs": st.handoffs(),
        "duplicates_sent": len(keys) - len(set(keys)),
        "events": [dict(r) for r in st.db.execute("SELECT event_id, at, type, status FROM events ORDER BY at, event_id")],
        "log": [dict(r) for r in st.db.execute("SELECT seq, at, kind, message FROM log ORDER BY seq DESC LIMIT 60")],
        "mail_down_until": mail.is_down("mail.send", st.get("clock") or ""),
        "project": files.project,
        "llm": st.get("llm") or {"provider": "rules", "model": "rules-v1", "usd": 0, "calls": 0},
    }
