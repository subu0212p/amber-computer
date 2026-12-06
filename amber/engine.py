"""Amber Computer runtime: processes a stream of events over days, keeps every decision in a
durable store, and executes outward actions exactly once.

Exactly-once, step by step:
 1. An event is handled inside one SQLite transaction: world facts are applied, the policy
    proposes actions under *semantic* keys (e.g. remind:S-001:2), and the event is marked done.
    A crash before COMMIT leaves no trace, so the event is simply handled again.
 2. Proposed actions already in the ledger are never inserted twice.
 3. Executing an action writes `executing` first (commit), then calls the tool with the key as
    an idempotency header, then writes `done` (commit).
 4. On start-up, any `executing` action is reconciled against the tool (was the email sent?)
    before anything is retried.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
from pathlib import Path

from .agent import planner, risk
from .agent.interpret import interpret
from .llm import LLM
from .store import Store
from .tools.mailbox import Mailbox, ToolUnavailable
from .tools.project_files import ProjectFiles

CONFIDENCE_FLOOR = 0.7
REMINDER_EVERY_BDAYS = 3
MAX_REMINDERS = 2


class SimulatedCrash(BaseException):
    """Raised (or os._exit) by fault injection to model a process dying mid-action."""


def bdays_between(a: dt.date, b: dt.date) -> int:
    """Business days after a up to and including b."""
    n, d = 0, a
    while d < b:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def init_run(scenario_dir: Path, run_dir: Path, fresh: bool = True) -> Path:
    scenario_dir, run_dir = Path(scenario_dir), Path(run_dir)
    if fresh and run_dir.exists():
        shutil.rmtree(run_dir)
    (run_dir / "reports").mkdir(parents=True, exist_ok=True)
    if not (run_dir / "world").exists():
        shutil.copytree(scenario_dir, run_dir / "world", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    st = Store(run_dir / "state.db")
    st.begin()
    for line in (run_dir / "world" / "scenario.jsonl").read_text().splitlines():
        e = json.loads(line)
        st.db.execute("INSERT OR IGNORE INTO events(event_id,at,type,payload) VALUES(?,?,?,?)",
                      (e["event_id"], e["at"], e["type"], json.dumps(e["payload"])))
    st.set("process_state", "stopped")
    st.commit()
    return run_dir


class Engine:
    def __init__(self, run_dir: Path, llm: LLM | None = None, safe: bool = True, crash_mode: str = "raise",
                 fault: dict | None = None):
        self.run = Path(run_dir)
        self.st = Store(self.run / "state.db")
        self.mail = Mailbox(self.run / "mailbox.db", dedupe=safe)
        self.files = ProjectFiles(self.run / "world")
        self.llm = llm or LLM()
        self.safe = safe
        self.crash_mode = crash_mode
        self.fault = fault or {}          # e.g. {"tool_call": 3, "phase": "after"} for eval sweeps
        self.tool_calls = self.st.get("tool_calls", 0)
        self._event_fault = None
        self._recover()

    # ------------------------------------------------------------------ util
    @property
    def now(self) -> str:
        return self.st.get("clock", "")

    @property
    def today(self) -> dt.date:
        return dt.date.fromisoformat(self.now[:10])

    def _emails(self) -> dict:
        return {r["message_id"]: json.loads(r["raw"]) for r in self.mail.db.execute("SELECT * FROM inbox")}

    # ------------------------------------------------------------- recovery
    def _recover(self):
        prev = self.st.get("process_state")
        self.st.begin()
        if prev == "running":
            self.st.log("recovery", "Unclean shutdown detected: resuming from durable state")
        elif prev == "stopped" and self.st.get("job"):
            self.st.log("recovery", "Clean restart: resuming from durable state")
        for a in self.st.actions("status='executing'"):
            if self.safe:
                prior = self.mail.find(a["key"])
                if prior:
                    self.st.log("reconcile", f"{a['key']}: mailbox shows it was already sent before the crash -> marked done, NOT re-sent",
                                key=a["key"], outbox_id=prior["id"])
                    self._mark_done(a, {"message_id": prior["id"], "reconciled": True})
                    continue
                self.st.log("reconcile", f"{a['key']}: no record at tool; will retry", key=a["key"])
            back = "approved" if a["requires_approval"] else "proposed"
            self.st.update_action(a["key"], status=back)
        self.st.set("process_state", "running")
        self.st.set("pid", os.getpid())
        self.st.commit()

    def shutdown(self, why: str = "Planned stop"):
        self.st.begin()
        self.st.set("process_state", "stopped")
        self.st.log("lifecycle", f"{why}: state flushed, no actions in flight",
                    in_flight=len(self.st.actions("status='executing'")))
        self.st.commit()

    # ---------------------------------------------------------------- events
    def next_event(self) -> dict | None:
        r = self.st.db.execute("SELECT * FROM events WHERE status='pending' ORDER BY at, event_id LIMIT 1").fetchone()
        if not r:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        return d

    def step(self) -> dict | None:
        ev = self.next_event()
        if not ev:
            return None
        self.handle(ev)
        return ev

    def handle(self, ev: dict):
        self.st.begin()
        try:
            self.st.set("clock", ev["at"])
            self.st.log("event", _describe(ev), event_id=ev["event_id"], type=ev["type"])
            handler = getattr(self, "on_" + ev["type"], None)
            if handler is None:
                self.st.log("warning", f"Unknown event type {ev['type']!r} ignored", event_id=ev["event_id"])
            else:
                handler(ev["payload"], ev)
            if self.st.get("job"):
                self._refresh_risk()
                self._propose()
                self._derive_plan_status()
            self.st.set("llm", {"provider": self.llm.provider, "model": self.llm.model, **self.llm.stats})
            self.st.db.execute("UPDATE events SET status='done', processed_at=? WHERE event_id=?", (ev["at"], ev["event_id"]))
            self.st.commit()
        except BaseException:
            self.st.rollback()
            raise
        self._event_fault = ev["payload"].get("fault")
        try:
            self.execute_ready()
        finally:
            self._event_fault = None
        if ev["type"] in ("day_start", "end_of_window"):
            self.write_report(final=ev["type"] == "end_of_window")

    # ----------------------------------------------------------- handlers
    def on_job_assigned(self, p, ev):
        steps, auth, how = planner.make_plan(p["job"], self.llm)
        self.st.set("job", {"text": p["job"], "assigned_by": p["assigned_by"], "assigned_at": ev["at"],
                            "authority": auth, "planned_by": how})
        self.st.set_plan(steps)
        for i, r in enumerate(self.files.table("submittal_register.csv"), start=2):
            rec = {**r, "_row": i, "vendor": self.files.vendor(r["vendor_id"])[0]["name"],
                   "promised_date": None, "promise_history": [], "reminders_sent": 0, "reminders_unanswered": 0,
                   "last_reminder_on": None, "last_response_on": None, "docs_received": {}, "missing_docs": [],
                   "submitted_on": None, "deviation": None, "escalation": None, "history": []}
            self.st.put_reg(rec)
        self.st.log("plan", f"Plan created ({how}): {len(steps)} steps; authority from {auth['source']}",
                    steps=[s["title"] for s in steps], authority=auth)

    def on_day_start(self, p, ev):
        pass

    def on_tick(self, p, ev):
        pass

    def on_tool_outage(self, p, ev):
        self.mail.set_outage(p["tool"], p["until"], p.get("note", ""))

    def on_tool_restored(self, p, ev):
        self.mail.set_outage(p["tool"], None)

    def on_process_restart(self, p, ev):
        pass

    def on_planned_stop(self, p, ev):
        pass

    def on_end_of_window(self, p, ev):
        job = self.st.get("job")
        self._propose_action("report:final", "send_email", None, auto=True, reason="End of monitoring window: final report to PM",
                             payload={"to": job["assigned_by"], "cc": [], "subject": "Helios DC-2 submittal chase - final report",
                                      "body": "(rendered at send time from reports/final.md)", "kind": "final_report"},
                             citations=[{"source": "derived", "note": "see reports/final.json"}], confidence=0.9)

    def on_schedule_update(self, p, ev):
        path = self.run / "world" / "schedule.csv"
        lines = path.read_text().splitlines()
        hdr = lines[0].split(",")
        for i, line in enumerate(lines[1:], 1):
            cols = line.split(",")
            if cols[0] == p["activity_id"]:
                old = dict(zip(hdr, cols))
                old_start, old_float = old["start"], old["total_float_days"]
                cols[hdr.index("start")] = p["new_start"]
                cols[hdr.index("total_float_days")] = str(p["new_total_float_days"])
                lines[i] = ",".join(cols)
        path.write_text("\n".join(lines) + "\n")
        self.st.log("world", f"Schedule system changed {p['activity_id']}: start {old_start} -> {p['new_start']}, "
                             f"float {old_float} -> {p['new_total_float_days']}d ({p['reason']})", activity=p["activity_id"])

    def on_human_decision(self, p, ev):
        self.decide(p["action_ref"], p["decision"], p["by"], p.get("note", ""))

    def on_document_uploaded(self, p, ev):
        sid = p["submittal_id"]
        cite = {"source": "portal", "uploaded_by": p["uploaded_by"], "files": [f["filename"] for f in p["files"]], "at": ev["at"]}
        from .tools.project_files import classify_document
        atts = [{"filename": f["filename"], "doc_type": classify_document(f["filename"], f.get("title", ""))} for f in p["files"]]
        self._apply_submission(sid, atts, cite)

    def on_email_received(self, p, ev):
        email = p["email"]
        if not self.mail.deliver(email, ev["at"]):
            self.st.log("dedupe", f"Duplicate delivery of {email['message_id']} ignored (already processed)",
                        message_id=email["message_id"])
            return
        open_regs = [r for r in self.st.regs() if r["status"] != "Approved"]
        facts = interpret(email, self.today, open_regs, self.files, self.llm)
        self.st.log("interpret", f"Email {email['message_id']} -> {facts['submittal_id'] or 'UNMATCHED'} "
                                 f"{facts['intents']} conf {facts['confidence']} ({facts['method']})", facts=facts)
        sid = facts["submittal_id"]
        if not sid or facts["confidence"] < CONFIDENCE_FLOOR:
            self.st.add_handoff(f"review-email:{email['message_id']}", sid, "Could not confidently interpret email",
                                f"From {email['from']}: '{email['subject']}'. Matched to {sid or 'nothing'}; "
                                f"confidence {facts['confidence']}. Not applied.", facts["citations"], facts["confidence"])
            return
        reg = self.st.reg(sid)
        reg["reminders_unanswered"] = 0
        reg["last_response_on"] = self.now[:10]
        reg["history"].append(f"{self.now} reply received ({', '.join(facts['intents'])})")
        self.st.put_reg(reg)
        if facts["promised_date"]:
            reg = self.st.reg(sid)
            prev = reg["promised_date"]
            reg["promise_history"].append({"date": facts["promised_date"], "said_on": self.now[:10],
                                           "citation": facts["citations"][-1] if facts["citations"] else None})
            reg["promised_date"] = facts["promised_date"]
            reg["history"].append(f"{self.now} vendor promised {facts['promised_date']}" + (f" (was {prev})" if prev else ""))
            self.st.put_reg(reg)
            self.st.log("register", f"{sid}: promised date {prev or 'none'} -> {facts['promised_date']}", submittal=sid)
        if facts["attachments"]:
            cite = {"source": "email", "message_id": email["message_id"], "quote": email["subject"]}
            self._apply_submission(sid, facts["attachments"], cite)
        if facts["deviation_quote"]:
            reg = self.st.reg(sid)
            words = [w.strip(".,;:()").lower() for w in facts["deviation_quote"].split() if len(w) > 4]
            words += [w.lower() for w in facts["deviation_quote"].replace("-", " ").split() if w[:-2].isdigit()]
            spec_c = self.files.spec_find(reg["spec_section"], [w for w in words if w not in ("specified", "please")])
            email_c = next(c for c in facts["citations"] if c.get("quote") == facts["deviation_quote"])
            reg["deviation"] = {"quote": facts["deviation_quote"], "spec": spec_c}
            reg["status"] = "Submitted - deviation flagged"
            reg["history"].append(f"{self.now} deviation flagged for engineer review")
            self.st.put_reg(reg)
            self.st.add_handoff(f"deviation:{sid}", sid, "Vendor deviation from spec - needs engineer of record",
                                f"Vendor: \"{facts['deviation_quote']}\"  Spec: \"{spec_c['quote'] if spec_c else 'no matching clause found'}\". "
                                "Amber will not accept or reject a deviation.", [email_c] + ([spec_c] if spec_c else []), 0.5)
            self.st.log("handoff", f"{sid}: deviation handed to human (engineer review)", submittal=sid)

    def _apply_submission(self, sid: str, atts: list[dict], cite: dict):
        reg = self.st.reg(sid)
        for a in atts:
            if a["doc_type"]:
                reg["docs_received"][a["doc_type"]] = {"file": a["filename"], "on": self.now[:10], "citation": cite}
            else:
                self.st.add_handoff(f"unclassified:{sid}:{a['filename']}", sid, "Attachment type not recognised",
                                    f"{a['filename']} could not be matched to a required document; not counted.", [cite], 0.4)
        required = reg["required_docs"].split(";")
        missing = [d for d in required if d not in reg["docs_received"]]
        reg["missing_docs"] = missing
        reg["reminders_unanswered"] = 0
        if not missing:
            reg["submitted_on"] = self.now[:10]
            if reg["status"] != "Submitted - deviation flagged":
                reg["status"] = "Submitted"
            reg["history"].append(f"{self.now} package complete ({len(required)}/{len(required)} required documents)")
        else:
            reg["status"] = "Submitted - incomplete"
            reg["history"].append(f"{self.now} package incomplete, missing {missing}")
        self.st.put_reg(reg)
        self.st.log("register", f"{sid}: {reg['status']} ({len(required) - len(missing)}/{len(required)} required documents)",
                    submittal=sid, missing=missing)

    # --------------------------------------------------------------- policy
    def _refresh_risk(self):
        for reg in self.st.regs():
            self.st.put_risk(reg["submittal_id"], risk.forecast(reg, self.today, self.files))

    def _propose_action(self, key, typ, sid, *, auto: bool, reason: str, payload: dict, citations: list, confidence: float):
        a = {"key": key, "type": typ, "submittal_id": sid, "payload": payload, "requires_approval": not auto,
             "status": "proposed" if auto else "awaiting_approval", "reason": reason, "citations": citations,
             "confidence": confidence}
        if self.st.insert_action(a):
            verb = "Proposed" if auto else "Needs PM approval:"
            self.st.log("propose", f"{verb} {key} - {reason}", key=key, requires_approval=not auto)

    def _propose(self):
        if self.st.get("job_closed"):
            return
        job = self.st.get("job")
        auth_auto = " ".join(job["authority"]["auto"])
        reminders_auto = "routine reminders" in auth_auto
        risks = {r["submittal_id"]: r for r in self.st.risks()}
        proj = self.files.project
        for reg in self.st.regs():
            sid = reg["submittal_id"]
            ven, ven_c = self.files.vendor(reg["vendor_id"])
            r = risks.get(sid, {})
            reg_c = {"source": "submittal_register.csv", "row": reg["_row"], "key": sid, "field": "due_date", "value": reg["due_date"]}
            if reg["status"] == "Approved" or reg["submitted_on"]:
                continue
            due = dt.date.fromisoformat(reg["due_date"])
            promise = reg["promised_date"]
            future_promise = promise and dt.date.fromisoformat(promise) >= self.today
            # ---- routine reminders --------------------------------------------------
            if (self.today > due and not future_promise and not reg["docs_received"] and reg["reminders_sent"] < MAX_REMINDERS
                    and (reg["reminders_sent"] == 0 or bdays_between(dt.date.fromisoformat(reg["last_reminder_on"]), self.today) >= REMINDER_EVERY_BDAYS)):
                n = reg["reminders_sent"] + 1
                days_late = (self.today - due).days
                body = (f"Hello {ven['name'].replace(' (synthetic)', '')} team,\n\n"
                        f"Submittal {sid} ({reg['title']}, spec {reg['spec_section']}) was due on {reg['due_date']} and is now {days_late} days overdue. "
                        f"It feeds activity {reg['activity_id']} ({r.get('activity', '')}), starting {r.get('activity_start', '')}.\n\n"
                        "Please send the package, or a firm date for it, by reply.\n\nThank you,\nAmber (on behalf of the Helios DC-2 project team)")
                self._propose_action(f"remind:{sid}:{n}", "send_email", sid, auto=reminders_auto,
                                     reason=f"{sid} is {days_late} days overdue; reminder {n} of {MAX_REMINDERS}",
                                     payload={"to": ven["submittal_contact"], "cc": [], "kind": "reminder", "n": n,
                                              "subject": f"Helios DC-2 - {sid} {reg['title']} - overdue (reminder {n})", "body": body},
                                     citations=[reg_c, {"source": "vendors.csv", "row": ven_c["row"], "key": ven["vendor_id"], "field": "submittal_contact", "value": ven["submittal_contact"]}],
                                     confidence=0.95)
            # ---- missing documents --------------------------------------------------
            if reg["docs_received"] and reg["missing_docs"]:
                spec_cs = [c for c in (self.files.spec_cite_doc(reg["spec_section"], d) for d in reg["missing_docs"]) if c]
                lines = "\n".join(f"  - {c['quote']}  (spec {reg['spec_section']}, page {c['page']})" for c in spec_cs)
                self._propose_action(f"request_docs:{sid}:{'+'.join(reg['missing_docs'])}", "send_email", sid, auto=reminders_auto,
                                     reason=f"{sid} package is missing {', '.join(reg['missing_docs'])}",
                                     payload={"to": ven["submittal_contact"], "cc": [], "kind": "missing_docs",
                                              "subject": f"Helios DC-2 - {sid} incomplete - missing {', '.join(reg['missing_docs'])}",
                                              "body": f"Hello,\n\nThank you for the {sid} package. Checked against the specification, it is missing:\n{lines}\n\n"
                                                      "We cannot start review until these are received.\n\nThank you,\nAmber (Helios DC-2 project team)"},
                                     citations=spec_cs + [list(reg["docs_received"].values())[0]["citation"]], confidence=0.93)
            # ---- escalation (always needs approval) ---------------------------------
            unresponsive = reg["reminders_unanswered"] >= MAX_REMINDERS and reg["last_reminder_on"] and \
                bdays_between(dt.date.fromisoformat(reg["last_reminder_on"]), self.today) >= 1 and \
                (r.get("p50_days", 0) > 0 or bdays_between(dt.date.fromisoformat(reg["last_reminder_on"]), self.today) >= 5)
            ph = reg["promise_history"]
            slipped = len(ph) >= 2 and ph[-1]["date"] > ph[-2]["date"] and r.get("level") == "high"
            if unresponsive or slipped:
                why = (f"{reg['reminders_unanswered']} reminders unanswered" if unresponsive else
                       f"promise slipped {ph[-2]['date']} -> {ph[-1]['date']}")
                cc = [proj["gc_pm"]] + ([proj["owner_rep"]] if r.get("level") == "high" else [])
                body = (f"Hello,\n\nI am escalating submittal {sid} ({reg['title']}) on Helios DC-2: {why}.\n"
                        f"Our forecast puts activity {reg['activity_id']} ({r.get('activity')}) at risk of {r.get('p50_days')}-{r.get('p90_days')} days of delay "
                        f"(approval needed by {r.get('approval_needed_by')}).\n\nPlease confirm a recovery date and what you need from us.\n\n"
                        "Regards,\nAmber, for the Helios DC-2 project team")
                cites = [reg_c] + r.get("citations", [])[:2] + ([ph[-1]["citation"]] if slipped and ph[-1].get("citation") else [])
                self._propose_action(f"escalate:{sid}", "send_email", sid, auto=False,
                                     reason=f"Escalate {sid} to vendor management: {why}; " + (f"forecast delay {r.get('p50_days')}-{r.get('p90_days')} d" if r.get('p90_days') else "no schedule impact yet"),
                                     payload={"to": ven["pm_contact"], "cc": cc, "kind": "escalation",
                                              "subject": f"ESCALATION - Helios DC-2 - {sid} {reg['title']}", "body": body},
                                     citations=cites, confidence=0.8)

    def _still_valid(self, a: dict) -> tuple[bool, str]:
        sid = a["submittal_id"]
        if not sid:
            return True, ""
        reg = self.st.reg(sid)
        kind = a["payload"].get("kind")
        if kind == "reminder":
            if reg["docs_received"] or reg["submitted_on"]:
                return False, "superseded: vendor has since sent documents"
            if reg["promised_date"] and reg["promised_date"] >= self.now[:10]:
                return False, f"superseded: vendor promised {reg['promised_date']}"
        if kind == "missing_docs":
            wanted = a["key"].split(":")[2].split("+")
            if not any(d in reg["missing_docs"] for d in wanted):
                return False, "superseded: documents have since arrived"
        if kind == "escalation" and reg["submitted_on"] and not reg["missing_docs"]:
            return False, "superseded: package complete"
        return True, ""

    # ------------------------------------------------------------ approvals
    def decide(self, key: str, decision: str, by: str, note: str = "") -> str:
        return record_decision(self.st, key, decision, by, note)

    def execute_ready_if_decided(self):
        if self.st.db.execute("SELECT 1 FROM actions WHERE status='approved' LIMIT 1").fetchone():
            self.execute_ready()

    # ------------------------------------------------------------- execution
    def execute_ready(self):
        for a in self.st.actions("status IN ('proposed','approved','retry_wait')"):
            if a["next_attempt_at"] and a["next_attempt_at"] > self.now:
                continue
            ok, why = self._still_valid(a)
            if not ok:
                self.st.begin()
                self.st.update_action(a["key"], status="cancelled", reason=a["reason"] + f" [{why}]")
                self.st.log("cancel", f"{a['key']} cancelled before sending - {why}", key=a["key"])
                self.st.commit()
                continue
            self._execute(a)

    def _fault_check(self, phase: str, tool: str):
        f = self.fault
        if f and f.get("tool_call") == self.tool_calls and f.get("phase") == phase:
            self.fault = {}
            self._die(f"injected crash {phase} tool call #{self.tool_calls}")
        ef = self._event_fault
        if ef and phase == "after" and ef.get("crash_after_tool") == tool:
            self._event_fault = None
            self._die(f"injected crash right after {tool} returned, before the ledger was updated")

    def _die(self, why: str):
        with open(self.run / "step_log.jsonl", "a") as fh:
            fh.write(json.dumps({"at": self.now, "kind": "crash", "message": "PROCESS KILLED: " + why}) + "\n")
        self.st.db.execute("INSERT INTO log(at,wall,kind,message,data) VALUES(?,strftime('%s','now'),'crash',?, '{}')",
                           (self.now, "PROCESS KILLED: " + why))
        if self.crash_mode == "exit":
            os._exit(137)
        raise SimulatedCrash(why)

    def _execute(self, a: dict):
        p = a["payload"]
        if p.get("kind") == "final_report":
            p = {**p, "body": self._final_report_body()}
        # 1. write-ahead intent
        self.tool_calls += 1
        self.st.begin()
        self.st.update_action(a["key"], status="executing", attempts=a["attempts"] + 1, payload=p)
        self.st.set("tool_calls", self.tool_calls)
        self.st.commit()
        self._fault_check("before", "mail.send")
        # 2. side effect with idempotency key
        try:
            res = self.mail.send(to=p["to"], cc=p.get("cc", []), subject=p["subject"], body=p["body"],
                                 idem_key=a["key"], now=self.now)
        except ToolUnavailable as e:
            until = self.mail.is_down("mail.send", self.now)
            self.st.begin()
            self.st.update_action(a["key"], status="retry_wait", next_attempt_at=until,
                                  result={"error": str(e)})
            self.st.log("tool_error", f"{a['key']}: {e}; will retry after {until}", key=a["key"])
            self.st.commit()
            return
        self._fault_check("after", "mail.send")
        # 3. confirm
        self.st.begin()
        self._mark_done(a, res)
        self.st.commit()

    def _mark_done(self, a: dict, res: dict):
        self.st.update_action(a["key"], status="done", result=res)
        sid, kind = a["submittal_id"], a["payload"].get("kind")
        if sid and kind == "reminder":
            reg = self.st.reg(sid)
            reg["reminders_sent"] += 1
            reg["reminders_unanswered"] += 1
            reg["last_reminder_on"] = self.now[:10]
            reg["history"].append(f"{self.now} reminder {reg['reminders_sent']} sent")
            self.st.put_reg(reg)
        if sid and kind == "escalation":
            reg = self.st.reg(sid)
            reg["escalation"] = {**(reg["escalation"] or {}), "sent_on": self.now[:10]}
            reg["history"].append(f"{self.now} escalated to vendor PM")
            self.st.put_reg(reg)
        if kind == "final_report":
            self.st.set("job_closed", True)
            self._derive_plan_status()
        to = a["payload"]["to"]
        self.st.log("action", f"SENT {a['key']} -> {to}" + (" (reconciled)" if res.get("reconciled") else ""),
                    key=a["key"], to=to, outbox_id=res.get("message_id"))

    # ---------------------------------------------------------- plan status
    def _derive_plan_status(self):
        acts = self.st.actions()
        regs = self.st.regs()
        def st_for(tool: str) -> str:
            if tool in ("files.read", "risk.forecast"):
                return "done"
            if tool in ("mail.read", "register.update"):
                return "active"
            if tool == "mail.send":
                return "active" if any(a["status"] in ("proposed", "approved", "retry_wait", "executing") for a in acts) else (
                    "done" if any(a["status"] == "done" for a in acts) else "pending")
            if tool == "spec.check":
                return "done" if any(r["docs_received"] for r in regs) else "pending"
            if tool == "approval.request":
                return "waiting" if any(a["status"] == "awaiting_approval" for a in acts) else (
                    "done" if any(a["requires_approval"] for a in acts) else "pending")
            if tool == "handoff":
                return "waiting" if self.st.handoffs() else "pending"
            if tool == "report.write":
                return "done" if self.st.get("job_closed") else "active"
            return "pending"
        order = ["waiting", "active", "pending", "done"]
        if self.st.get("job_closed"):
            for s in self.st.plan():
                self.st.set_plan_status(s["step_no"], "waiting" if "handoff" in s["tools"] and self.st.handoffs() else "done")
            return
        for s in self.st.plan():
            sts = [st_for(t) for t in s["tools"]] or ["pending"]
            self.st.set_plan_status(s["step_no"], min(sts, key=order.index))

    # -------------------------------------------------------------- reports
    def snapshot(self) -> dict:
        risks = risk.rank(self.st.risks())
        regs = {r["submittal_id"]: r for r in self.st.regs()}
        emails = self._emails()
        items = []
        for r in risks:
            reg = regs[r["submittal_id"]]
            cites = r.get("citations", [])
            items.append({
                "submittal_id": r["submittal_id"], "title": reg["title"], "vendor": reg["vendor"], "status": reg["status"],
                "promised_date": reg["promised_date"], "missing_docs": reg["missing_docs"],
                "schedule_risk_days": {"p50": r["p50_days"], "p90": r["p90_days"]}, "level": r.get("level", "low"),
                "basis": r.get("basis"), "math": r.get("math"), "confidence": r.get("confidence"),
                "needs_human": r.get("confidence", 1) < CONFIDENCE_FLOOR or bool(reg["deviation"]),
                "citations": cites + ([reg["promise_history"][-1]["citation"]] if reg["promise_history"] else []),
                "citations_verified": all(self.files.verify_citation(c, emails) for c in cites),
            })
        acts = self.st.actions()
        return {
            "project": self.files.project["name"], "as_of": self.now, "job": self.st.get("job"),
            "items": items,
            "actions": {"sent": [a["key"] for a in acts if a["status"] == "done"],
                        "awaiting_approval": [a["key"] for a in acts if a["status"] == "awaiting_approval"],
                        "rejected": [a["key"] for a in acts if a["status"] == "rejected"],
                        "cancelled": [a["key"] for a in acts if a["status"] == "cancelled"],
                        "retrying": [a["key"] for a in acts if a["status"] == "retry_wait"]},
            "handoffs": [{k: h[k] for k in ("id", "submittal_id", "reason", "detail", "citations", "confidence")} for h in self.st.handoffs()],
            "model": {"provider": self.llm.provider, "model": self.llm.model, **self.llm.stats},
        }

    def write_report(self, final: bool = False):
        snap = self.snapshot()
        name = "final" if final else f"day-{self.now[:10]}"
        (self.run / "reports" / f"{name}.json").write_text(json.dumps(snap, indent=2, default=str))
        (self.run / "reports" / f"{name}.md").write_text(render_md(snap))
        self.st.begin()
        self.st.log("report", f"Wrote reports/{name}.md and .json", report=name)
        self.st.commit()

    def _final_report_body(self) -> str:
        return render_md(self.snapshot())


def record_decision(st: Store, key: str, decision: str, by: str, note: str = "") -> str:
    """Record a human approve/reject. Safe to call from any process (dashboard, MCP, CLI);
    the agent process picks approved actions up and executes them exactly once."""
    a = st.action(key)
    own_tx = not st._in_tx
    if own_tx:
        st.begin()
    try:
        if not a:
            msg = f"No action {key} to decide on"
        elif a["status"] != "awaiting_approval":
            msg = f"{key} already {a['status']} - decision ignored (no duplicate)"
        else:
            status = "approved" if decision == "approve" else "rejected"
            st.update_action(key, status=status, decided_by=by, decision_note=note)
            if a["submittal_id"]:
                reg = st.reg(a["submittal_id"])
                reg["escalation"] = {"status": status, "by": by, "note": note, "on": (st.get("clock") or "")[:10]}
                reg["history"].append(f"{st.get('clock')} escalation {status} by {by}")
                st.put_reg(reg)
            msg = f"{key} {status.upper()} by {by}" + (f": \"{note}\"" if note else "")
        st.log("approval", msg, key=key, decision=decision)
        if own_tx:
            st.commit()
    except BaseException:
        if own_tx:
            st.rollback()
        raise
    return msg


def render_md(s: dict) -> str:
    out = [f"# {s['project']} - submittal chase status", f"As of {s['as_of']}", "", "## Schedule risk (ranked)", "",
           "| Submittal | Item | Status | Delay to install (P50-P90) | Basis | Conf. |", "|---|---|---|---|---|---|"]
    for i in s["items"]:
        rng = f"{i['schedule_risk_days']['p50']}-{i['schedule_risk_days']['p90']} days"
        out.append(f"| {i['submittal_id']} | {i['title']} | {i['status']} | {rng} | {i['basis']} | {i['confidence']} |")
    out += ["", "## Actions", ""]
    for k, v in s["actions"].items():
        out.append(f"- **{k.replace('_', ' ')}**: {', '.join(v) if v else 'none'}")
    out += ["", "## Needs a human", ""]
    out += [f"- {h['submittal_id'] or '-'}: {h['reason']} - {h['detail']}" for h in s["handoffs"]] or ["- none"]
    out += ["", "## Sources", ""]
    for i in s["items"]:
        for c in i["citations"]:
            out.append(f"- {i['submittal_id']}: " + ", ".join(f"{k}={v}" for k, v in c.items()))
    m = s["model"]
    out += ["", f"_Model: {m['provider']}/{m['model']}, {m['calls']} calls, ${m['usd']:.4f}._"]
    return "\n".join(out) + "\n"


def _describe(ev: dict) -> str:
    p, t = ev["payload"], ev["type"]
    if t == "email_received":
        return f"Email from {p['email']['from']}: {p['email']['subject']}" + (" [redelivery]" if p.get("redelivery") else "")
    if t == "document_uploaded":
        return f"Portal upload for {p['submittal_id']}: {len(p['files'])} files"
    if t == "tool_outage":
        return f"{p['tool']} outage until {p['until']} ({p.get('note', '')})"
    if t == "schedule_update":
        return f"Schedule update {p['activity_id']}"
    if t == "human_decision":
        return f"PM decision on {p['action_ref']}: {p['decision']}"
    if t == "job_assigned":
        return f"Job assigned by {p['assigned_by']}"
    return t.replace("_", " ")
