import asyncio
import datetime as dt
import json
from collections import Counter
from pathlib import Path

import pytest

from amber.agent.interpret import interpret, parse_date
from amber.engine import Engine, init_run, record_decision
from amber.llm import LLM
from amber.runner import run_scenario
from amber.tools.project_files import ProjectFiles

SCEN = Path(__file__).resolve().parent.parent / "data" / "helios_dc2"
GT = json.loads((SCEN.parent.parent / "eval" / "ground_truth.json").read_text())


def sends(eng):
    return [m["idem_key"] for m in eng.mail.outbox()]


@pytest.fixture(scope="module")
def golden(tmp_path_factory):
    return run_scenario(SCEN, tmp_path_factory.mktemp("g") / "run", llm=LLM("rules"))


def test_golden_sends_exactly_expected(golden):
    assert sorted(sends(golden)) == sorted(GT["must_send"])
    assert not set(GT["must_not_send"]) & set(sends(golden))


def test_final_register(golden):
    regs = {r["submittal_id"]: r for r in golden.st.regs()}
    assert {k: regs[k]["status"] for k in GT["final_status"]} == GT["final_status"]
    assert regs["S-003"]["promised_date"] == "2027-01-29"
    assert [p["date"] for p in regs["S-003"]["promise_history"]] == ["2027-01-22", "2027-01-29"]


def test_deviation_handed_off_with_both_sources(golden):
    h = {x["id"]: x for x in golden.st.handoffs()}["deviation:S-001"]
    srcs = {c["source"] for c in h["citations"]}
    assert "email" in srcs and any(s.startswith("specs/26_24_13") for s in srcs)
    assert any("65 kA" in c.get("quote", "") for c in h["citations"])


def test_rejected_escalation_never_sent(golden):
    a = golden.st.action("escalate:S-003")
    assert a["status"] == "rejected" and "escalate:S-003" not in sends(golden)


def test_outage_reminder_cancelled_not_sent(golden):
    assert golden.st.action("remind:S-004:1")["status"] == "cancelled"


def test_every_citation_verifies(golden):
    snap = golden.snapshot()
    assert all(i["citations_verified"] for i in snap["items"])
    files = ProjectFiles(golden.run / "world")
    fake = {"source": "specs/26_24_13_switchboards.md", "page": 2, "line": 12, "quote": "Short-circuit current rating: 42 kA"}
    assert not files.verify_citation(fake)


@pytest.mark.parametrize("k", range(1, 12))
@pytest.mark.parametrize("phase", ["before", "after"])
def test_crash_anywhere_no_duplicates(tmp_path, k, phase):
    eng = run_scenario(SCEN, tmp_path / "r", llm=LLM("rules"), fault={"tool_call": k, "phase": phase})
    got = sends(eng)
    assert max(Counter(got).values()) == 1
    assert sorted(got) == sorted(GT["must_send"])


def test_naive_baseline_duplicates(tmp_path):
    eng = run_scenario(SCEN, tmp_path / "r", llm=LLM("rules"), safe=False)
    assert max(Counter(sends(eng)).values()) > 1   # why the ledger exists


def test_decision_is_idempotent(tmp_path):
    run = tmp_path / "r"
    init_run(SCEN, run)
    eng = Engine(run, llm=LLM("rules"))
    from amber.engine import SimulatedCrash
    while (ev := eng.next_event()) and not (ev["type"] == "human_decision"):
        try:
            eng.handle(ev)
        except SimulatedCrash:
            eng = Engine(run, llm=LLM("rules"))
    msg1 = record_decision(eng.st, "escalate:S-001", "approve", "pm")
    eng.execute_ready()
    msg2 = record_decision(eng.st, "escalate:S-001", "approve", "pm")
    eng.execute_ready()
    assert "APPROVED" in msg1 and "already" in msg2
    assert sends(eng).count("escalate:S-001") == 1


class FakeLLM(LLM):
    def __init__(self, out):
        super().__init__("rules")
        self.provider, self.out = "fake", out

    def json(self, system, user, max_tokens=800):
        self.stats["calls"] += 1
        return self.out


def test_hallucinated_date_is_dropped_and_handed_off():
    files = ProjectFiles(SCEN)
    regs = [{**r, "_row": i} for i, r in enumerate(files.table("submittal_register.csv"), 2)]
    email = {"message_id": "<x>", "from": "submittals@northwind-thermal.example", "subject": "S-003",
             "body": "We are working on it.", "attachments": []}
    llm = FakeLLM({"submittal_id": "S-003", "intents": ["promise"], "promised_date": "2027-02-01",
                   "promised_date_quote": "We will send it by February 1, 2027.", "confidence": 0.95, "attachments": []})
    f = interpret(email, dt.date(2027, 1, 20), regs, files, llm)
    assert f["promised_date"] is None and f["confidence"] < 0.7 and f["dropped_unverified"]


def test_model_matcher_disagreement_lowers_confidence():
    files = ProjectFiles(SCEN)
    regs = [{**r, "_row": i} for i, r in enumerate(files.table("submittal_register.csv"), 2)]
    email = {"message_id": "<y>", "from": "submittals@northwind-thermal.example", "subject": "S-003 drawings",
             "body": "Drawings by January 30, 2027.", "attachments": []}
    llm = FakeLLM({"submittal_id": "S-001", "intents": ["promise"], "promised_date": "2027-01-30",
                   "promised_date_quote": "Drawings by January 30, 2027.", "confidence": 0.9, "attachments": []})
    assert interpret(email, dt.date(2027, 1, 20), regs, files, llm)["confidence"] < 0.7


def test_dates():
    t = dt.date(2027, 1, 20)
    assert parse_date("by January 22, 2027.", t) == dt.date(2027, 1, 22)
    assert parse_date("Revised date: 15 Feb 2027.", t) == dt.date(2027, 2, 15)
    assert parse_date("on 2027-02-10 once", t) == dt.date(2027, 2, 10)
    assert parse_date("no date here", t) is None


def test_mcp_server_tools(tmp_path):
    from amber.mcp_server import build
    srv = build(tmp_path / "mcp", SCEN)

    async def go():
        names = {t.name for t in await srv.list_tools()}
        assert {"start_job", "advance", "ingest_event", "list_pending_approvals", "decide", "get_status", "restart"} <= names
        await srv.call_tool("start_job", {"job": json.loads((SCEN / "scenario.jsonl").read_text().splitlines()[0])["payload"]["job"]})
        await srv.call_tool("advance", {"n": 13})
        pend = await srv.call_tool("list_pending_approvals", {})
        return pend
    out = asyncio.run(go())
    assert "escalate:S-001" in json.dumps(out, default=str)


def test_provider_http_paths(monkeypatch):
    import httpx
    from amber import llm as L

    class R:
        def __init__(self, body): self.body = body
        def raise_for_status(self): pass
        def json(self): return self.body

    def fake_post(url, **kw):
        if "messages" in url:
            assert kw["headers"]["x-api-key"] == "k"
            return R({"content": [{"type": "text", "text": 'ok {"a": 1}'}], "usage": {"input_tokens": 1000, "output_tokens": 200}})
        return R({"choices": [{"message": {"content": '{"b": 2}'}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    a = L.LLM("anthropic", "claude-haiku-5-5")
    assert a.json("s", "u") == {"a": 1}
    assert a.stats["calls"] == 1 and a.stats["usd"] > 0
    o = L.LLM("openai", "qwen3:8b")
    assert o.json("s", "u") == {"b": 2}
