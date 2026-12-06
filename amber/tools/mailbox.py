"""Mock company mail system (stands in for Outlook/Gmail/Exchange). It is a separate database
from the agent's state, like a real external system. It supports:
  * outage windows (tool failure injection)
  * an idempotency key header (X-Amber-Idempotency-Key) that the agent can look up after a
    crash to learn whether a send already happened. With dedupe on, it also refuses to send
    the same key twice (defence in depth; real systems often lack this, so the agent's own
    ledger is the primary guarantee).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


class ToolUnavailable(Exception):
    pass


class Mailbox:
    def __init__(self, path: Path, dedupe: bool = True):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, idem_key TEXT, sent_at TEXT,
          to_addr TEXT, cc TEXT, subject TEXT, body TEXT);
        CREATE TABLE IF NOT EXISTS inbox (message_id TEXT PRIMARY KEY, received_at TEXT, raw TEXT);
        CREATE TABLE IF NOT EXISTS tool_state (tool TEXT PRIMARY KEY, down_until TEXT, note TEXT);
        """)
        self.dedupe = dedupe

    # ---- failure injection ------------------------------------------
    def set_outage(self, tool: str, until: str | None, note: str = ""):
        if until is None:
            self.db.execute("DELETE FROM tool_state WHERE tool=?", (tool,))
        else:
            self.db.execute("INSERT INTO tool_state(tool,down_until,note) VALUES(?,?,?) ON CONFLICT(tool) DO UPDATE SET down_until=excluded.down_until, note=excluded.note",
                            (tool, until, note))

    def is_down(self, tool: str, now: str) -> str | None:
        r = self.db.execute("SELECT down_until FROM tool_state WHERE tool=?", (tool,)).fetchone()
        return r["down_until"] if r and now < r["down_until"] else None

    # ---- inbox --------------------------------------------------------
    def deliver(self, email: dict, now: str) -> bool:
        """Deliver an inbound email. Returns False when the same Message-ID was already delivered."""
        try:
            self.db.execute("INSERT INTO inbox(message_id,received_at,raw) VALUES(?,?,?)",
                            (email["message_id"], now, json.dumps(email)))
            return True
        except sqlite3.IntegrityError:
            return False

    # ---- outbox -------------------------------------------------------
    def find(self, idem_key: str) -> dict | None:
        r = self.db.execute("SELECT * FROM outbox WHERE idem_key=? ORDER BY id LIMIT 1", (idem_key,)).fetchone()
        return dict(r) if r else None

    def send(self, *, to: str, cc: list[str], subject: str, body: str, idem_key: str, now: str) -> dict:
        down = self.is_down("mail.send", now)
        if down:
            raise ToolUnavailable(f"mail.send unavailable until {down}")
        if self.dedupe:
            prior = self.find(idem_key)
            if prior:
                return {"message_id": prior["id"], "duplicate_suppressed": True}
        cur = self.db.execute("INSERT INTO outbox(idem_key,sent_at,to_addr,cc,subject,body) VALUES(?,?,?,?,?,?)",
                              (idem_key, now, to, json.dumps(cc), subject, body))
        return {"message_id": cur.lastrowid, "duplicate_suppressed": False}

    def outbox(self) -> list[dict]:
        out = []
        for r in self.db.execute("SELECT * FROM outbox ORDER BY id"):
            d = dict(r)
            d["cc"] = json.loads(d["cc"])
            out.append(d)
        return out
