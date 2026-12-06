"""Reads an inbound vendor email and turns it into cited facts:
which submittal it is about, what the vendor did (submitted / promised a date / slipped /
took a deviation), which documents are attached. Works with a model (LLM mode) or without
(rules mode). In both modes every fact must carry a verbatim quote that is re-checked against
the email; a fact whose quote is not found is dropped and confidence falls, so the agent
hands the item to a human instead of guessing."""
from __future__ import annotations

import datetime as dt
import re

from ..llm import LLM, LLMError
from ..tools.project_files import DOC_TYPES, ProjectFiles, classify_document

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
MON_RE = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_RE = re.compile(r"\b" + MON_RE + r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)
ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
DMY_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + MON_RE + r"\b\.?(?:,?\s+(\d{4}))?", re.I)
DEVIATION_RE = re.compile(r"in lieu of|take exception|exception to|deviat|substitut", re.I)
DELAY_RE = re.compile(r"delay|backlog|slip|push(?:ed)? out|now be|revised date", re.I)
PROMISE_RE = re.compile(r"\bwill\b|\bby\b|resubmit|now be|expect|revised date|pushed|moved to", re.I)

SYSTEM = """You read construction procurement emails for a general contractor's submittal agent.
Return ONE JSON object, nothing else:
{"submittal_id": "S-xxx or null", "intents": ["submission"|"promise"|"delay"|"deviation"|"question"|"other"],
 "promised_date": "YYYY-MM-DD or null", "promised_date_quote": "verbatim sentence fragment containing the date or null",
 "deviation_quote": "verbatim fragment describing any exception/deviation or null",
 "attachments": [{"filename": "...", "doc_type": one of %s or null}],
 "confidence": 0.0-1.0}
Rules: quotes must be copied character-for-character from the email. Never invent a date, submittal or document.
If you cannot tell which submittal the email is about, use null."""


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def parse_date(s: str, today: dt.date) -> dt.date | None:
    m = ISO_RE.search(s)
    if m:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    m1, m2 = DATE_RE.search(s), DMY_RE.search(s)
    if not m1 and not m2:
        return None
    if m2 and (not m1 or m2.start() < m1.start()):
        day_s, mon_s, yr_s = m2[1], m2[2], m2[3]
    else:
        mon_s, day_s, yr_s = m1[1], m1[2], m1[3]
    mon = MONTHS[next(k for k in MONTHS if k.startswith(mon_s.lower()[:3]))]
    year = int(yr_s) if yr_s else today.year
    try:
        d = dt.date(year, mon, int(day_s))
    except ValueError:
        return None
    if not yr_s and d < today - dt.timedelta(days=60):
        d = dt.date(year + 1, mon, int(m[2]))
    return d


def match_submittal(email: dict, open_regs: list[dict], files: ProjectFiles) -> tuple[str | None, float, dict | None]:
    text = email["subject"] + "\n" + email["body"]
    ids = {r["submittal_id"] for r in open_regs}
    found = [s for s in dict.fromkeys(re.findall(r"S-\d{3}", text)) if s in ids]
    if len(found) == 1:
        q = next(s for s in _sentences(text) if found[0] in s)
        return found[0], 0.97, {"source": "email", "message_id": email["message_id"], "quote": q}
    v = files.vendor_by_email(email["from"])
    if v:
        mine = [r for r in open_regs if r["vendor_id"] == v["vendor_id"]]
        if len(mine) == 1:
            return mine[0]["submittal_id"], 0.75, {"source": "email", "message_id": email["message_id"],
                                                   "quote": email["from"]}
    return None, 0.0, None


def interpret_rules(email: dict, today: dt.date, sid: str | None) -> dict:
    text = email["subject"] + "\n" + email["body"]
    out = {"intents": [], "promised_date": None, "promised_date_quote": None, "deviation_quote": None,
           "attachments": [{"filename": a["filename"], "doc_type": classify_document(a["filename"], a.get("title", ""))}
                           for a in email.get("attachments", [])]}
    if out["attachments"]:
        out["intents"].append("submission")
    for s in _sentences(email["body"]):
        d = parse_date(s, today)
        if d and PROMISE_RE.search(s) and not out["promised_date"]:
            out["promised_date"], out["promised_date_quote"] = d.isoformat(), s
            out["intents"].append("promise")
            if DELAY_RE.search(s):
                out["intents"].append("delay")
        if DEVIATION_RE.search(s) and not out["deviation_quote"]:
            out["deviation_quote"] = s
            out["intents"].append("deviation")
    if not out["intents"]:
        out["intents"].append("other")
    known = sum(1 for a in out["attachments"] if a["doc_type"])
    unknown = len(out["attachments"]) - known
    out["confidence"] = 0.92 if (out["intents"] != ["other"] and unknown == 0) else 0.55
    return out


def interpret(email: dict, today: dt.date, open_regs: list[dict], files: ProjectFiles, llm: LLM) -> dict:
    sid, match_conf, match_cite = match_submittal(email, open_regs, files)
    method = "rules"
    res = None
    if llm.enabled:
        ctx = "\n".join(f"{r['submittal_id']}: {r['title']} (vendor {r['vendor_id']})" for r in open_regs)
        user = (f"Today is {today.isoformat()}.\nOpen submittals:\n{ctx}\n\nEMAIL\nFrom: {email['from']}\nSubject: {email['subject']}\n\n"
                f"{email['body']}\n\nAttachments: " + ", ".join(f"{a['filename']} ({a.get('title', '')})" for a in email.get("attachments", [])))
        try:
            res = llm.json(SYSTEM % list(DOC_TYPES), user)
            method = f"llm:{llm.model}"
            if res.get("submittal_id") and res["submittal_id"] != sid:
                # model and deterministic matcher disagree -> do not guess
                res["confidence"] = min(float(res.get("confidence", 0.5)), 0.4)
                res["disagreement"] = f"model said {res['submittal_id']}, matcher said {sid}"
        except LLMError as e:
            res = None
            method = f"rules (llm failed: {e})"
    rules = interpret_rules(email, today, sid)
    if res is None:
        res = rules
    else:
        # Two independent readers: the model and the deterministic extractor. Where they disagree on a
        # fact that drives an action, confidence drops below the floor and a human decides.
        if (res.get("promised_date") or None) != (rules.get("promised_date") or None):
            res["confidence"] = min(float(res.get("confidence", 0.5)), 0.5)
            res["disagreement"] = (res.get("disagreement") or "") + f" date: model {res.get('promised_date')} vs rules {rules.get('promised_date')}"
        valid = {a["filename"]: a.get("doc_type") for a in res.get("attachments", []) if a.get("doc_type") in DOC_TYPES}
        res["attachments"] = [{"filename": a["filename"], "doc_type": valid.get(a["filename"]) or a["doc_type"]} for a in rules["attachments"]]
        if bool(res.get("deviation_quote")) != bool(rules.get("deviation_quote")) and not res.get("deviation_quote"):
            res["deviation_quote"] = rules["deviation_quote"]   # never let a model hide a deviation the keyword scan saw

    # ---- validation: every fact needs a verbatim quote from this email --------------------
    text = email["subject"] + "\n" + email["body"]
    cites, dropped = [], []
    if match_cite:
        cites.append(match_cite)
    if res.get("promised_date"):
        q = res.get("promised_date_quote") or ""
        d = parse_date(q, today) if q else None
        if q and q in text and d and d.isoformat() == res["promised_date"]:
            cites.append({"source": "email", "message_id": email["message_id"], "quote": q})
        else:
            dropped.append(("promised_date", res["promised_date"]))
            res["promised_date"] = None
    if res.get("deviation_quote"):
        q = res["deviation_quote"]
        if q in text:
            cites.append({"source": "email", "message_id": email["message_id"], "quote": q})
        else:
            dropped.append(("deviation", q))
            res["deviation_quote"] = None
    names = {a["filename"] for a in email.get("attachments", [])}
    res["attachments"] = [a for a in res.get("attachments", []) if a["filename"] in names]
    conf = float(res.get("confidence", 0.5)) * (match_conf if sid else 0.0)
    if dropped:
        conf = min(conf, 0.45)
    return {"submittal_id": sid, "intents": res.get("intents", []), "promised_date": res.get("promised_date"),
            "deviation_quote": res.get("deviation_quote"), "attachments": res["attachments"],
            "citations": cites, "confidence": round(conf, 2), "method": method, "dropped_unverified": dropped,
            "disagreement": res.get("disagreement")}
