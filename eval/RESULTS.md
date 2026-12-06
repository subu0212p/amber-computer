# Evaluation results (rules/rules-v1)

| Check | Result |
|---|---|
| Scenario checks (extraction, register, sends, holds, handoffs, ranking, citations) | **28/28** |
| Crash sweep, Amber: runs (kill before + after each of 11 tool calls) | 22 |
| Amber: runs with a duplicate email | **0** |
| Amber: runs with a missing or extra action vs clean run | **0** |
| Naive baseline (no ledger reconciliation): runs with a duplicate email | 21 of 22 (25 duplicate emails) |
| Unseen vendor emails parsed correctly (rules mode) | 13/14 |
| Full 10-day scenario wall time | 0.108 s (3.7 ms per event) |
| Model cost for the run | $0.0000 (0 model calls) |

Failed scenario checks: none

Unseen-email misses: c05 (handed to human)
