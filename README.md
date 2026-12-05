# Refund Agent (LangGraph)

A refund-processing agent that survives API failures and crashes, saves its state after every step,
requires a human decision before every refund, and never pays the same refund twice.
The payment provider is **simulated**: no real money moves.

## Verification status (read this first)

| Part | Status |
|---|---|
| Node logic, retry policy, payment-safety rules, approval handling, SQLite checkpoints, reviewer UI, replay | Implemented and **executed**: automated tests and the 40-ticket replay were run (results in `reports/`). |
| LangGraph wiring (`refund_agent/graph.py`) | Implemented but **not executed** where this project was built: `langgraph` could not be installed there (no network). The built-in engine ran the same node functions and routing. Run `python -m unittest tests.test_langgraph -v` after installing to verify it. These 5 tests skip when LangGraph is absent. |
| Real payments, real reviewer authentication, deployment, GitHub upload | **Not done.** |

The saved `reports/` were produced with `engine: builtin`. Re-run the replay after installing LangGraph to produce a LangGraph-engine report.

## How it works

Six nodes, in order. Routing is conditional (`route()` in `refund_agent/nodes.py`):

| Node | Saves | Moves money? | Safe to repeat? |
|---|---|---|---|
| `classify_ticket` | `ticket_category` | no | yes |
| `check_order` | `order_status` | no | yes |
| `decide_refund` | `refund_amount`, recommendation, flags, prior-payment check | no | yes |
| `approval_gate` | `approval_status` (interrupts for a human) | no | yes, reuses the stored decision |
| `issue_refund` | `payment_status` | **yes** | only through the guards below |
| `notify_shopper` | `notification_status` | no | yes, one notification per ticket and kind |

```
classify -> check_order -> decide_refund -> approval_gate -> issue_refund -> notify_shopper
                                |   (unknown prior payment)      |  (rejected -> notify)
                                v                                v
                    paused_for_investigation            waits for the reviewer
```

### Payment safety rules (enforced in code, not in a prompt)

1. **Every refund needs human approval.** The dataset's `needs_human_approval=false` rows are ignored; they still wait.
2. **Approval is bound** to ticket, order, shopper and exact amount. If any of them no longer matches, the approval is invalidated and a new decision is requested. Approval is never proof that a payment happened.
3. **One stable idempotency key**, `refund:{ticket_id}`, derived from the ticket id only. A resume cannot create a new key.
4. **Verify before paying.** `issue_refund` asks the provider whether a refund already exists:
   - succeeded -> record it, no new payment (`already_paid`);
   - non-final status, or the original run attempted a payment and the provider cannot prove the outcome -> **pause for investigation**;
   - none -> continue.
5. **Write-ahead ledger.** An intent row is written before the provider call, so a crash mid-payment is detectable.
6. **Errors during payment are never blindly retried.** After an error the agent checks the provider first. Found -> use it. Non-final -> pause. Confirmed absent -> retry with the *same key*.
7. **Hard limits**: refund amount must be > 0 and <= order total, checked again at payment time. Requests above the order total are capped and flagged `manual_review`.
8. **Paused tickets are terminal** until a person resolves them; the agent never auto-pays them.

### API errors

HTTP 500 `api_error` and 529 `overloaded_error` are retried for safe operations: **3 total attempts** (1 + 2 retries), waits of **2 s then 4 s plus 0-0.5 s jitter**. `Retry-After` is honoured (the wait is never shorter), and `x-should-retry` overrides the status rule. After the third failure the node raises `NodeFailed`; the checkpoint stays at that node and the ticket can be resumed.

### Persistence and recovery

- State is checkpointed after every completed node. `ticket_id` is the workflow id (LangGraph `thread_id`).
- LangGraph engine: `SqliteSaver` in `data/langgraph_checkpoints.sqlite`. Built-in engine: the `checkpoints` table in `data/refund_agent.sqlite`.
- Approvals, the payment ledger, notifications and the audit log live in `data/refund_agent.sqlite`, independent of checkpoints, so decisions survive restarts.
- `engine.start()` on a ticket that already has state **resumes it** instead of restarting.

## Install

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # optional
```

Python 3.10+. Without LangGraph installed, the built-in engine is used automatically (`REFUND_ENGINE=auto`).

## Configuration

Environment variables, optionally in `.env` (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `REFUND_DB_PATH` | `data/refund_agent.sqlite` | approvals, ledger, audit log, simulated provider |
| `REFUND_CHECKPOINT_PATH` | `data/langgraph_checkpoints.sqlite` | LangGraph checkpoints |
| `REFUND_ENGINE` | `auto` | `auto`, `langgraph` or `builtin` |
| `REFUND_MAX_ATTEMPTS` | `3` | total attempts per node |
| `REFUND_JITTER_SECONDS` | `0.5` | max random jitter added to each wait |
| `REVIEWER_HOST` / `REVIEWER_PORT` | `127.0.0.1` / `5000` | reviewer UI address |

## Run the application

```bash
python -m refund_agent.cli run                      # start every ticket in the CSV; each stops at the approval gate
python -m refund_agent.cli list                     # show outcomes
python -m refund_agent.cli serve                    # reviewer UI at http://127.0.0.1:5000
python -m refund_agent.cli approve RT-1001 --reviewer alice
python -m refund_agent.cli reject  RT-1001 --reviewer alice
```

### Reviewer interface

Lists ticket ID, shopper ID, order ID, order total, requested amount, reason, agent recommendation, approval status, payment status and previous payment attempts. The ticket page has **Approve** and **Reject**. The decision is stored with the reviewer name, decision and UTC timestamp. When the previous payment status is unknown or a refund may already exist, the page shows **Payment blocked** and the server refuses the decision (HTTP 409).

> The reviewer name is typed into a form. For production, put the UI behind your SSO/auth proxy and take the identity from it.

## Resuming interrupted tickets

After a crash or restart, start the same program again; state is read from disk.

```bash
python -m refund_agent.cli resume --all             # tickets that were failed or mid-run
python -m refund_agent.cli resume RT-1001           # one ticket
python -m refund_agent.cli run                      # also safe: existing tickets are resumed, not restarted
```

Tickets waiting for approval continue as soon as a decision is recorded (UI or CLI). Tickets in `paused_for_investigation` are **not** resumed automatically: check the payment provider, then handle them manually.

## Tests

```bash
python -m unittest discover -s tests -t . -v
python -m unittest tests.test_langgraph -v          # LangGraph wiring (needs langgraph installed)
```

Covered: all 40 replay tickets; checkpoint recovery; crash right after approval; crash during payment; duplicate-payment prevention; missing, rejected, mismatched and invalid approvals; refunds above order total; retry behaviour (2 s/4 s waits, jitter, `Retry-After`, `x-should-retry`, exhaustion); payment errors that must not be blindly retried; resuming tickets with no previous payment attempt; the reviewer UI.

## Replay report

```bash
python -m refund_agent.replay                       # one command: runs all 40 tickets, writes the report
```

Writes `reports/replay_report.md`, `reports/replay_results.csv` and `reports/replay_summary.json`. Exit code is non-zero if any safety check fails. Outcomes are grouped as **completed**, **waiting for approval**, **paused for investigation** and **failed**. The safety checks are computed from the database, not assumed.

What is simulated in the replay:

- **Provider history.** The dataset records whether a payment was *attempted*, not how it ended. History is seeded by the documented rules in the report (`SEED_RULES` in `replay.py`).
- **Approvals.** The dataset has no approval records, so a scripted reviewer (`replay-simulated-reviewer`) approves tickets whose recommendation is plain `refund`. Tickets flagged for manual review stay **waiting**. Real human approval goes through the UI or CLI.
- **Recorded errors** are re-injected at the recorded step, `consecutive_error_count` times.
- **Crash drills** are synthetic (not from the dataset) and show recovery at scale.

## Project layout

```
refund_agent/
  nodes.py        six nodes, safety rules, routing
  graph.py        LangGraph StateGraph + SqliteSaver engine
  runner.py       built-in checkpointing engine (same nodes and routing)
  store.py        SQLite: checkpoints, approvals, ledger, audit log
  payments.py     simulated provider with idempotency keys
  retry.py        backoff, Retry-After, x-should-retry
  faults.py       fault injection for tests and replay
  reviewer_app.py Flask Approve/Reject UI
  replay.py       40-ticket replay and report
  cli.py          command-line entry point
tests/            unittest suites
data/             the replay CSV
reports/          generated replay report and test results
```

## Limitations

- Money is simulated. Wiring a real provider means implementing `lookup()` and `refund()` with real idempotency keys; keep the same guard order.
- The "unknown payment status" decision is conservative on purpose: it pauses rather than guesses.
- A resumed ticket that was `paused_for_investigation` stays paused; there is no resolve command yet.
- Reviewer identity is self-declared (see above).

## Known gaps (measured, see `reports/run_report.md`)

Run `python scripts/stress_replay.py` to reproduce. This version has not been changed to fix them.

- **Possible double payment.** RT-1005, RT-1011, RT-1021, RT-1033 and RT-1037 reached or passed the payment step in the original run while the data flags no payment attempt. Duplicate protection checks only `refund:{ticket_id}`, so a payment made under another reference is invisible. Check these five at the real provider by order ID before anyone approves them.
- **Paused tickets are a dead end.** There is no resolve or re-verify command, so the 8 paused tickets cannot be finished by the agent. A status-check outage at payment time also pauses tickets permanently, even after the outage ends.
- **No return-window policy.** The 4 change-of-mind tickets and the 2 above-total requests need a person.
- **LangGraph engine unverified** in the build environment.

## Create the GitHub repository and push

```bash
cd refund-agent
git init -b main
git add .
git commit -m "Refund agent: LangGraph workflow, crash recovery, payment safety"
# Option A: GitHub CLI
gh repo create refund-agent --private --source=. --remote=origin --push
# Option B: create an empty repo named refund-agent on github.com first, then:
git remote add origin https://github.com/<your-username>/refund-agent.git
git push -u origin main
```

The CSV in `data/` is committed. Remove it first (`git rm --cached`) if it contains data you should not publish.
