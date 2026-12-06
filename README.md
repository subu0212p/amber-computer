# Amber Computer

**A durable agent for multi-day construction procurement work.** It takes a job in plain English, works it across days of late replies, slipping dates, missing documents, tool outages and restarts, and **never sends the same email twice**. It asks a human before anything irreversible and cites the source of every answer.

Built for the **Kaya AI Grand Challenge (Edition 2)**: **Track 01 (Amber General Intelligence), Challenge 1.3: Multi-day work.**

**Team Black Bulls** (Students division): Subodh Shailendra Patel and P Manthan, IIT Bombay.

![dashboard](docs/dashboard.jpg)

---

## What it does (the demo job)

> *"Chase all overdue submittals on Helios DC-2 and keep chasing until they are in. Check every package that comes in against the spec and ask for anything missing. Tell me which items put the schedule at risk, with a range, and update the submittal register as things change. You may send routine reminders to the vendor's registered submittal contact without asking me. Ask me before you escalate to anyone else, change the schedule, or accept a deviation."*

Over a simulated 10 business days (29 events, `data/helios_dc2/scenario.jsonl`), Amber Computer:

| Day | What happens in the world | What the agent does |
|---|---|---|
| 1 | Job assigned | Plans 8 steps, reads its **authority** from the job text, forecasts risk, sends 3 routine reminders |
| 2 | UPS vendor sends a complete package; chiller vendor promises 22 Jan | Updates the register; re-forecasts with the vendor's historical promise slip; every fact quoted from the email |
| 3 | **Mail relay outage**; generator package uploaded **without seismic certificate** | Queues sends for retry; checks the package against spec 26 32 13 §1.3.B; **cancels a stale reminder**; requests the missing document once the relay is back |
| 4 | **Process killed** right after the mail server accepted an email, before the ledger recorded it | New process detects the unclean shutdown, **asks the mailbox** about the idempotency key, marks it done, **does not resend** |
| 5 | Owner pulls energization forward a week | Switchboard becomes critical (22–36 days); **escalation proposed, PM approves**, sent once |
| 6 | Switchboard vendor submits at 50 kA *in lieu of* the specified 65 kA | Flags the deviation, **hands it to the engineer** with both citations (email sentence and spec line); never accepts or rejects it itself |
| 7 | Chiller vendor slips to 29 Jan | Risk turns high; escalation proposed; **PM rejects** and nothing is sent |
| 8 | Same email **delivered twice**; seismic certificate arrives | Duplicate ignored by Message-ID; generator package complete |
| 9 | CRAH vendor ignored two reminders; **planned stop** overnight | Escalation approved and sent; clean shutdown; clean resume |
| 10 | End of window | Cited final report to the PM (`reports/final.md` + `.json`) |

Result: **9 emails sent, 0 duplicates**, 1 escalation rejected, 1 reminder cancelled, 1 deviation handed to a human.

## Quick start

```bash
git clone https://github.com/subu0212p/amber-computer.git && cd amber-computer
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

amber run                 # whole 10-day scenario in ~0.1 s; prints the cited final report
amber eval                # crash sweep + accuracy evaluation (about 5 s)
pytest -q                 # 35 tests
```

Watch it live (two terminals):

```bash
amber init --run runs/live
amber dashboard --run runs/live                          # http://127.0.0.1:8765
amber agent --run runs/live --manual --interactive       # always-on agent; approve/reject in the dashboard
amber advance --run runs/live -n 3                       # let it handle the next 3 events (or let it run: drop --manual, use --pace 2)
```

The Day 4 event kills the agent process for real (`os._exit`). Start `amber agent ...` again and watch it reconcile.

Other commands: `amber status`, `amber approve escalate:S-001 --run ...`, `amber reject ...`, `amber log`, `amber mcp`.

## Use it from Amber (MCP)

```bash
amber mcp --run runs/mcp        # stdio MCP server
```

Claude Desktop / any MCP client config:

```json
{ "mcpServers": { "amber-computer": { "command": "amber", "args": ["mcp", "--run", "/absolute/path/runs/mcp"] } } }
```

| Tool | Purpose |
|---|---|
| `start_job(job, assigned_by)` | Plain-English job → plan, authority, first actions |
| `ingest_event(type, at, payload)` | Push a real event (email, portal upload, schedule change, outage, PM decision) and handle it now. Redelivery-safe |
| `advance(n)` | Handle the next n queued events (scenario replay) |
| `list_pending_approvals()` | Drafts waiting for a human, with recipients, reason, sources, confidence |
| `decide(action_key, decision, by, note)` | Approve or reject; approved actions execute exactly once |
| `get_status()` / `get_report()` | Ranked P50–P90 schedule risk per submittal with citations and confidence; actions; handoffs; model cost |
| `get_log(last)` | Step log: every event, decision, tool call, retry, cancellation and reconciliation |
| `restart()` | Drop the in-memory agent and resume from disk |

All outputs are structured JSON.

## How it works

```
events ──► 1. handle event (ONE SQLite transaction) ──► 2. execute once ──► tools (mail, files, schedule)
            apply cited facts · re-forecast risk            write intent (executing)
            propose actions under semantic keys             call tool with idempotency key
            e.g. remind:S-001:2, escalate:S-003             record done
            mark event done                                 needs approval? wait for a human
                                        3. on start-up: reconcile every `executing` action with the tool before retrying
```

* **Semantic idempotency keys.** An action's identity is its *meaning* (`remind:S-001:2` = second reminder for S-001), not a random id. Replanning after a crash re-derives the same key, and the ledger refuses to insert it twice.
* **Write-ahead intent + reconciliation.** The only unsafe window is "the tool succeeded but we crashed before recording it". On restart, any `executing` action is looked up at the tool by its key (`X-Amber-Idempotency-Key`) before anything is retried.
* **Events are transactional.** Facts, proposals and "event done" commit together. A crash mid-event leaves no trace, so the event is replayed. Duplicate deliveries are dropped by Message-ID.
* **Actions are re-checked before they run.** A queued reminder is cancelled if the vendor has since sent documents or a date (Day 3).
* **Authority comes from the job text** (what it may do alone) with a fixed safety floor: escalation to anyone other than the registered contact, schedule changes, accepting deviations and commitments **always** ask. A model may narrow authority, never widen it.
* **Human gates are real states** (`awaiting_approval → approved/rejected`). Decisions can come from the dashboard, CLI or MCP, are idempotent, and are logged with who decided and why.

Code map: `amber/engine.py` (runtime, ledger, recovery, policy) · `amber/store.py` (SQLite state) · `amber/agent/interpret.py` (email reading + verification) · `amber/agent/risk.py` (forecast) · `amber/agent/planner.py` (plan + authority) · `amber/tools/` (mock mailbox with outage/crash injection, project files with citation checking) · `amber/mcp_server.py` · `amber/dashboard/` · `eval/` · `tests/`.

## Trust: citations, confidence, no fabrication

* **Every fact carries a source** that is re-opened and checked: email `message_id` + verbatim quote, `file.csv` + row + field + value, or `specs/<file>` + page + line + quote. The dashboard shows *"every input cited + verified"*; a fake quote fails `verify_citation` (tested).
* **Model output is never trusted on its own.** In LLM mode the model and a deterministic reader read each email independently. A date, deviation or document only counts if its quote is found verbatim in the email; if the two readers disagree, confidence drops below 0.7 and **a human decides**. A model may not hide a deviation the keyword scan saw. (Tests: `test_hallucinated_date_is_dropped_and_handed_off`, `test_model_matcher_disagreement_lowers_confidence`.)
* **Unmatched or unclear input goes to a human, not a guess**: unknown senders, unrecognised attachments, deviations.
* **Confidence per answer**: per email interpretation, per risk forecast (0.6 with no vendor information, up to 0.85 for a complete package) and per proposed action.
* **Forecasts are ranges with the arithmetic shown**: `approval needed by = activity start − fab lead − delivery buffer`; submit date from the vendor's promise plus their historical P50/P90 slip; delay = max(0, approval − needed − float).

## Evaluation (`amber eval` → `eval/RESULTS.md`)

| Check | Result |
|---|---|
| Scenario checks (extraction, final register, must-send, must-not-send, handoffs, risk ranking, citations) | **28/28** |
| Crash sweep: agent killed **before and after every tool call** (22 runs), Amber | **0** duplicate emails, **0** missing/extra actions |
| Same crashes, naive loop (no reconciliation, no dedupe) | 25 duplicate emails across 21 of 22 runs |
| Unseen vendor emails (`eval/email_cases.jsonl`, rules mode) | 13/14 (the miss is from an unknown sender and was handed to a human) |
| Full 10-day run | ~0.1 s, ~4 ms per event, $0 (rules mode) |
| Unit and integration tests | 35 passing |

The naive baseline also sees the scenario's scripted Day-4 crash in every run, which is why almost every naive run duplicates.

## Models, cost and speed

| Mode | Set | Used for | Cost / time per 10-day run |
|---|---|---|---|
| **rules** (default, offline) | nothing | deterministic extraction and templates | **$0**, ~0.1 s (measured) |
| **Claude** | `ANTHROPIC_API_KEY` (default model `claude-haiku-5-5`, override `AMBER_MODEL`) | plan + authority from job text; reading vendor emails | ~6 calls, ~2.7k input + ~0.9k output tokens. That is about $0.01 at $1/$5 per M tokens and about $0.02 at $3/$15. Adds ~1–3 s per call (estimate) |
| **OpenAI-compatible / local** | `OPENAI_BASE_URL`, `AMBER_MODEL` (e.g. Ollama `http://localhost:11434/v1`, `qwen3:8b`) | same | $0 locally; latency depends on hardware |

Token counts are estimated from prompt sizes. Set `AMBER_PRICE_IN` / `AMBER_PRICE_OUT` (USD per M tokens) and the run's actual tokens, latency and cost are metered into `get_report().model` and the dashboard. `tests/test_amber.py::test_provider_http_paths` checks request and response handling and cost metering for both providers. The demo runs in rules mode.

Email drafts are deterministic templates on purpose: anything that leaves the company is predictable and reviewable.

## Dataset

Everything in `data/helios_dc2/` is **synthetic and invented for this hackathon**: the project, six vendors (all `.example` domains), the register, schedule, spec excerpts, emails and uploads. No client data and no real companies or people. See [`docs/DATASET.md`](docs/DATASET.md) for how it was built. Rebuild the event stream with `python data/helios_dc2/build_scenario.py`.

## Limitations (honest)

* The world is simulated: mailbox, portal and scheduler are local mocks with the same failure modes as real ones (outage, accepted-then-crash, redelivery). Connecting real Outlook/Gmail and Procore/ACC is an adapter behind the same `send(..., idem_key)` / `find(idem_key)` interface. Real mail APIs without idempotency need the `find` side implemented by searching Sent Items for the header.
* The planner decomposes jobs over a fixed skill catalog. The *runtime* (ledger, approvals, recovery) is job-agnostic, but only the submittal-chase skills are implemented here.
* Calendar-day arithmetic in the forecast; vendor slip history is a per-vendor P50/P90, not a learned model.
* The rules reader handles common English date and phrasing patterns (13/14 on unseen emails). Anything unclear goes to a human.

## Repo layout

```
amber/            runtime, agent skills, tools, MCP server, dashboard, CLI
data/helios_dc2/  synthetic project + 10-day event stream (+ generator)
eval/             ground truth, unseen-email set, evaluation harness, RESULTS.md
tests/            pytest suite (crash at every point, hallucination guards, MCP)
docs/             dataset notes, screenshot
```
