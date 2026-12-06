"""Turns a plain-English job into (a) a step plan over the agent's skills and (b) the authority
the job grants: what the agent may do on its own and what needs a human. In LLM mode the model
proposes both; the result is validated against the skill catalog and the safety floor below,
and falls back to the rules template if invalid."""
from __future__ import annotations

import re

from ..llm import LLM, LLMError

SKILLS = {
    "files.read": "read the submittal register, schedule, vendor list and spec sections",
    "risk.forecast": "forecast P50-P90 schedule delay per open submittal with cited inputs",
    "mail.read": "read and interpret inbound vendor email and portal uploads",
    "register.update": "update the submittal register (internal record, reversible)",
    "spec.check": "check received documents against the spec's required submittals",
    "mail.send": "send email (idempotent, logged)",
    "approval.request": "ask the PM to approve an action before it runs",
    "handoff": "hand an item to a human when judgement or confidence is insufficient",
    "report.write": "write a cited status / risk report",
}

TEMPLATE = [
    {"title": "Load register, schedule, vendor list and specs", "tools": ["files.read"]},
    {"title": "Forecast schedule risk (P50-P90) for every open submittal", "tools": ["risk.forecast"]},
    {"title": "Chase overdue submittals with routine reminders", "tools": ["mail.send"]},
    {"title": "Read vendor replies; update register and forecasts", "tools": ["mail.read", "register.update", "risk.forecast"]},
    {"title": "Check incoming packages against spec; request missing documents", "tools": ["spec.check", "mail.send"]},
    {"title": "Escalate high-risk or unresponsive items (PM approval)", "tools": ["approval.request", "mail.send"]},
    {"title": "Hand deviations and low-confidence items to a human", "tools": ["handoff"]},
    {"title": "Report schedule risk daily and at end of window", "tools": ["report.write", "mail.send"]},
]

# Safety floor: these always need a human, whatever the job text says.
ALWAYS_APPROVAL = ["escalation to anyone other than the registered submittal contact",
                   "schedule changes", "accepting a deviation", "purchase orders or commitments"]


def authority_rules(job: str) -> dict:
    j = job.lower()
    auto = []
    if re.search(r"routine reminders?.{0,80}without asking", j):
        auto.append("routine reminders to the vendor's registered submittal contact")
        auto.append("requests for missing documents to the registered submittal contact")
    auto.append("internal register updates and reports to the PM who assigned the job")
    return {"auto": auto, "needs_approval": ALWAYS_APPROVAL,
            "source": "job text" if len(auto) > 1 else "default (every external email needs approval)"}


def make_plan(job: str, llm: LLM) -> tuple[list[dict], dict, str]:
    auth = authority_rules(job)
    if not llm.enabled:
        return [dict(s) for s in TEMPLATE], auth, "rules"
    system = ("You plan multi-day construction procurement jobs for an agent. Skills available:\n" +
              "\n".join(f"- {k}: {v}" for k, v in SKILLS.items()) +
              '\nReturn JSON {"steps": [{"title": "...", "tools": ["skill", ...]}], "auto_allowed": ["..."]}. '
              "5-10 steps. Use only listed skills. auto_allowed lists actions the job explicitly lets the agent take without asking.")
    try:
        out = llm.json(system, f"JOB:\n{job}", max_tokens=700)
        steps = [{"title": str(s["title"])[:90], "tools": [t for t in s.get("tools", []) if t in SKILLS]}
                 for s in out.get("steps", [])]
        if not (5 <= len(steps) <= 10) or any(not s["tools"] for s in steps):
            raise LLMError("plan failed validation")
        # the model may only *narrow* authority relative to the deterministic parse, never widen it
        if not out.get("auto_allowed"):
            auth = {**auth, "auto": auth["auto"][-1:], "source": "model found no explicit permission"}
        return steps, auth, f"llm:{llm.model}"
    except (LLMError, KeyError, TypeError) as e:
        return [dict(s) for s in TEMPLATE], auth, f"rules (llm plan rejected: {e})"
