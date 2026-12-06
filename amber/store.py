"""Durable agent state in SQLite. Everything the agent knows or has done lives here, so a
killed process can resume exactly where it stopped. One file per run: <run_dir>/state.db."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY, at TEXT, type TEXT, payload TEXT,
  status TEXT DEFAULT 'pending', processed_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS actions (
  key TEXT PRIMARY KEY, seq INTEGER, created_at TEXT, type TEXT, submittal_id TEXT,
  payload TEXT, requires_approval INTEGER, status TEXT, attempts INTEGER DEFAULT 0,
  next_attempt_at TEXT, result TEXT, reason TEXT, citations TEXT, confidence REAL,
  decided_by TEXT, decision_note TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS register (
  submittal_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS plan (
  step_no INTEGER PRIMARY KEY, title TEXT, tools TEXT, status TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS risk (
  submittal_id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS handoffs (
  id TEXT PRIMARY KEY, at TEXT, submittal_id TEXT, reason TEXT, detail TEXT,
  citations TEXT, confidence REAL, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, wall REAL, kind TEXT, message TEXT, data TEXT);
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self._in_tx = False
        self.log_file = self.path.with_name("step_log.jsonl")

    # ---- transactions -------------------------------------------------
    def begin(self):
        self.db.execute("BEGIN IMMEDIATE")
        self._in_tx = True

    def commit(self):
        self.db.execute("COMMIT")
        self._in_tx = False

    def rollback(self):
        if self._in_tx:
            self.db.execute("ROLLBACK")
            self._in_tx = False

    # ---- meta ---------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def set(self, key: str, value: Any):
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)))

    # ---- log ----------------------------------------------------------
    def log(self, kind: str, message: str, **data):
        at = self.get("clock", "")
        self.db.execute("INSERT INTO log(at,wall,kind,message,data) VALUES(?,?,?,?,?)",
                        (at, time.time(), kind, message, json.dumps(data, default=str)))
        with open(self.log_file, "a") as f:
            f.write(json.dumps({"at": at, "kind": kind, "message": message, **data}, default=str) + "\n")

    # ---- register -----------------------------------------------------
    def reg(self, sid: str) -> dict:
        r = self.db.execute("SELECT data FROM register WHERE submittal_id=?", (sid,)).fetchone()
        return json.loads(r["data"]) if r else {}

    def regs(self) -> list[dict]:
        return [json.loads(r["data"]) for r in self.db.execute("SELECT data FROM register ORDER BY submittal_id")]

    def put_reg(self, rec: dict):
        self.db.execute("INSERT INTO register(submittal_id,data) VALUES(?,?) ON CONFLICT(submittal_id) DO UPDATE SET data=excluded.data",
                        (rec["submittal_id"], json.dumps(rec)))

    # ---- actions ------------------------------------------------------
    def action(self, key: str) -> dict | None:
        r = self.db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
        return _action(r) if r else None

    def actions(self, where: str = "1=1", args: tuple = ()) -> list[dict]:
        return [_action(r) for r in self.db.execute(f"SELECT * FROM actions WHERE {where} ORDER BY seq", args)]

    def insert_action(self, a: dict) -> bool:
        """Insert a proposed action. Returns False if the key already exists (never duplicate)."""
        if self.action(a["key"]):
            return False
        seq = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM actions").fetchone()[0]
        self.db.execute(
            "INSERT INTO actions(key,seq,created_at,type,submittal_id,payload,requires_approval,status,reason,citations,confidence,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (a["key"], seq, self.get("clock"), a["type"], a.get("submittal_id"), json.dumps(a["payload"]),
             int(a["requires_approval"]), a["status"], a.get("reason", ""), json.dumps(a.get("citations", [])),
             a.get("confidence"), self.get("clock")))
        return True

    def update_action(self, key: str, **fields):
        for k in ("payload", "result", "citations"):
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k])
        fields["updated_at"] = self.get("clock")
        cols = ",".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE actions SET {cols} WHERE key=?", (*fields.values(), key))

    # ---- handoffs -----------------------------------------------------
    def add_handoff(self, hid: str, sid: str | None, reason: str, detail: str, citations: list, confidence: float) -> bool:
        if self.db.execute("SELECT 1 FROM handoffs WHERE id=?", (hid,)).fetchone():
            return False
        self.db.execute("INSERT INTO handoffs(id,at,submittal_id,reason,detail,citations,confidence) VALUES(?,?,?,?,?,?,?)",
                        (hid, self.get("clock"), sid, reason, detail, json.dumps(citations), confidence))
        return True

    def handoffs(self) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM handoffs ORDER BY at"):
            d = dict(r)
            d["citations"] = json.loads(d["citations"] or "[]")
            out.append(d)
        return out

    # ---- risk / plan --------------------------------------------------
    def put_risk(self, sid: str, data: dict):
        self.db.execute("INSERT INTO risk(submittal_id,data) VALUES(?,?) ON CONFLICT(submittal_id) DO UPDATE SET data=excluded.data",
                        (sid, json.dumps(data)))

    def risks(self) -> list[dict]:
        return [json.loads(r["data"]) for r in self.db.execute("SELECT data FROM risk")]

    def plan(self) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM plan ORDER BY step_no"):
            d = dict(r)
            d["tools"] = json.loads(d["tools"])
            out.append(d)
        return out

    def set_plan(self, steps: list[dict]):
        self.db.execute("DELETE FROM plan")
        for i, s in enumerate(steps, 1):
            self.db.execute("INSERT INTO plan(step_no,title,tools,status,detail) VALUES(?,?,?,?,?)",
                            (i, s["title"], json.dumps(s.get("tools", [])), s.get("status", "pending"), s.get("detail", "")))

    def set_plan_status(self, step_no: int, status: str, detail: str | None = None):
        if detail is None:
            self.db.execute("UPDATE plan SET status=? WHERE step_no=?", (status, step_no))
        else:
            self.db.execute("UPDATE plan SET status=?, detail=? WHERE step_no=?", (status, detail, step_no))


def _action(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["payload"] = json.loads(d["payload"] or "{}")
    d["result"] = json.loads(d["result"]) if d["result"] else None
    d["citations"] = json.loads(d["citations"] or "[]")
    d["requires_approval"] = bool(d["requires_approval"])
    return d
