<img src="docs/banner.svg" width="100%" alt="Agent Approval Gate. An agent wants to send a $250 credit, asks a human on Slack, waits three days, is approved, and the credit is sent once.">

# Agent Approval Gate: human-in-the-loop approval for AI agents with LangGraph and Slack

A human-in-the-loop approval gate for an AI agent, with a teardown of how it was built.

An accounts-receivable agent works an overdue invoice. It may read invoices and payment
history whenever it likes. Before it does anything that touches a customer or money
(sends a payment reminder, applies a credit above $100) the workflow stops, asks a human
in Slack (or on the command line), and waits. The answer can come days later, to a
different process, and the run carries on from the exact step it stopped at. Every
request, decision and side effect goes into a hash-chained audit log.

The point is not the agent. The point is the gate: the part that lets a finance team
say yes to running an agent at all.

What it guarantees, and the test that proves each one:

| Guarantee | Test |
|---|---|
| A run paused in one process resumes in another | `test_durability.py::test_pause_in_one_process_resume_in_another` |
| A crash after the email is sent does not send it again on recovery | `test_durability.py::test_crash_between_send_and_checkpoint` (kills the process with `os._exit`) |
| Two approvals of one request send one email | `test_gate.py::test_double_approve_sends_once`, `test_two_simultaneous_approvals` |
| A decision saved just before a crash is not lost | `test_gate.py::test_crash_after_decision_before_resume` |
| If the invoice was paid while waiting, the approved action refuses and says why | `test_gate.py::test_paid_while_waiting_is_refused` |
| A rejected action never runs; the model is told who rejected it and why | `test_gate.py::test_reject_skips_tool_and_tells_model` |
| Editing an audit row is detected | `test_audit.py::test_chain_verifies_then_breaks_on_edit` |
| Only allow-listed Slack users can decide; a second click gets "already decided" | `test_slack.py` |

## Architecture

![System design](docs/system-design.png)

```mermaid
flowchart LR
    subgraph entry[Entry points]
        CLI["gate CLI<br/>run / approve / reject / resume / audit"]
        SLACK["gate serve<br/>Slack Socket Mode"]
    end
    subgraph core[runner.py]
        START[start_run]
        DECIDE["decide<br/>(compare-and-set on approvals)"]
        RESUME["resume<br/>(crash recovery)"]
    end
    subgraph lg[LangGraph state machine]
        AGENT[agent<br/>model call]
        GATE{needs_approval?}
        APPROVAL["approval<br/>interrupt()"]
        TOOLS["tools<br/>idempotent execution"]
    end
    MODEL["ScriptedModel (default)<br/>or live model (AGENT_MODEL=live)"]
    subgraph sqlite[one SQLite file]
        CP[(checkpoints + writes)]
        APP[(customers, invoices, payments)]
        FX[(outbox, credits<br/>UNIQUE idempotency_key)]
        APPR[(approvals)]
        AUD[(audit<br/>hash chain)]
    end

    CLI --> START & DECIDE & RESUME
    SLACK --> DECIDE
    START & DECIDE & RESUME --> AGENT
    AGENT <--> MODEL
    AGENT --> GATE
    GATE -- "reads only" --> TOOLS
    GATE -- "email / big credit" --> APPROVAL
    GATE -- "no tool calls" --> DONE([done])
    APPROVAL --> TOOLS
    TOOLS --> AGENT
    lg -. every step .-> CP
    APPROVAL --> APPR
    DECIDE --> APPR
    TOOLS --> APP & FX
    APPROVAL & DECIDE & TOOLS --> AUD
```

### Pause and resume across processes

```mermaid
sequenceDiagram
    autonumber
    participant A as Process A<br/>gate run
    participant G as LangGraph
    participant DB as SQLite
    participant H as Human (Slack or CLI)
    participant B as Process B<br/>gate serve / gate approve

    A->>G: stream(input, thread_id)
    G->>DB: checkpoint after agent, tools, agent
    G->>DB: approval node: INSERT OR IGNORE approvals row, audit approval_requested
    G-->>A: interrupt(payload), checkpoint saved with the interrupt
    A->>H: post Approve / Reject buttons
    Note over A: process exits. Nothing is running.
    H->>B: clicks Approve (minutes or days later)
    B->>DB: UPDATE approvals SET status='approved' WHERE status='pending'
    alt row changed (first click)
        B->>DB: audit approved by U123
        B->>G: Command(resume={interrupt_id: decision})
        G->>G: re-run approval node from its first line, interrupt() now returns the decision
        G->>DB: tools node in one transaction: key unused, invoice still open, INSERT outbox, audit
        G->>DB: checkpoint, then agent, then end
        B->>H: edit message "Approved by @U123"
    else row unchanged (second click)
        B->>H: ephemeral "already approved by U123"
    end
```

## Quick start

Needs [uv](https://docs.astral.sh/uv/). No API key, no Slack token, no Docker.

```bash
uv sync
uv run pytest -q
bash scripts/demo.sh
```

Commands (`--db PATH` or `GATE_DB` picks the SQLite file, default `gate.db`):

```
gate run --invoice INV-1001 [--thread-id ID] [--script FILE.json]
gate pending
gate approve <thread_id> --by NAME
gate reject  <thread_id> --by NAME --reason TEXT
gate resume  <thread_id>          # finish a run whose process died mid-way
gate audit   <thread_id> [--verify]
gate outbox
gate serve                        # Slack listener
```

The fixture data (seeded on first use): `INV-1001` Acme $1,200 open, `INV-1002` Globex
$5,400 with $2,000 paid, `INV-1003` Initech paid, `INV-1004` Umbrella $80 open,
`INV-1005` Acme $15,000 open.

## Demo output

`bash scripts/demo.sh`, run on Windows 11 in Git Bash. Every `gate` call is a new
Python process. Real output, unedited:

```
== 1. process A starts a run; it stops at the risky step and exits
thread_id: demo-1
status:    paused
waiting:   Email Acme Corp <billing@acme.test> about INV-1001: "Reminder: invoice INV-1001 is past due"
answer:    gate approve demo-1 --by NAME  |  gate reject demo-1 --by NAME --reason TEXT

== 2. nothing is running now. What is waiting for a human?
demo-1  2026-12-19T13:03:49+00:00  Email Acme Corp <billing@acme.test> about INV-1001: "Reminder: invoice INV-1001 is past due"

== 3. outbox before approval (empty)

== 4. process B approves; the graph resumes from the checkpoint
thread_id: demo-1
status:    finished
output:    Finished working INV-1001.

== 5. a second approval is refused
error: already approved by alice at 2026-12-19T13:04:14+00:00
(exit code 2)

== 6. outbox after approval
2026-12-19T13:04:14+00:00  to=billing@acme.test  key=demo-1:call_2_0
  subject: Reminder: invoice INV-1001 is past due
  body:    Hello, our records show invoice INV-1001 is past due. Please arrange payment or reply if you think this is a mistake.

== 7. audit trail and hash-chain check
  1 2026-12-19T13:03:49+00:00 run_started              cli      {"invoice_id":"INV-1001","model":"scripted"}
  2 2026-12-19T13:03:49+00:00 tool_called              agent    {"args":{"invoice_id":"INV-1001"},"tool":"lookup_invoice","tool_call_id":"call_0_0"}
  3 2026-12-19T13:03:49+00:00 tool_called              agent    {"args":{"invoice_id":"INV-1001"},"tool":"get_payment_history","tool_call_id":"call_1_0"}
  4 2026-12-19T13:03:49+00:00 approval_requested       agent    {"args":{"body":"Hello, our records show invoice INV-1001 is past due. Please arrange payment or reply if you think this is a mistake.","invoice_id":"INV-1001","subject":"Reminder: invoice INV-1001 is past due"},"tool":"send_dunning_email","tool_call_id":"call_2_0"}
  5 2026-12-19T13:04:14+00:00 approved                 alice    {"reason":null,"tool_call_id":"call_2_0"}
  6 2026-12-19T13:04:14+00:00 tool_called              agent    {"args":{"body":"Hello, our records show invoice INV-1001 is past due. Please arrange payment or reply if you think this is a mistake.","invoice_id":"INV-1001","subject":"Reminder: invoice INV-1001 is past due"},"tool":"send_dunning_email","tool_call_id":"call_2_0"}
  7 2026-12-19T13:04:14+00:00 side_effect_executed     system   {"key":"demo-1:call_2_0","to":"billing@acme.test","tool":"send_dunning_email"}
  8 2026-12-19T13:04:14+00:00 run_finished             agent    {"output":"Finished working INV-1001."}
chain: OK
```

### Crash recovery, by hand

Process B approves, sends the email, and is killed with `os._exit(9)` before LangGraph
can save the checkpoint for the tools node. Process C runs `gate resume c1`. LangGraph
re-runs the tools node from its first line; the idempotency key stops the second send.
Real audit trail from that run:

```
  5 2026-12-19T13:05:05+00:00 approved                 alice    {"reason":null,"tool_call_id":"call_2_0"}
  6 2026-12-19T13:05:06+00:00 tool_called              agent    {"args":{...},"tool":"send_dunning_email","tool_call_id":"call_2_0"}
  7 2026-12-19T13:05:06+00:00 side_effect_executed     system   {"key":"c1:call_2_0","to":"billing@acme.test","tool":"send_dunning_email"}
  8 2026-12-19T13:05:13+00:00 tool_called              agent    {"args":{...},"tool":"send_dunning_email","tool_call_id":"call_2_0"}
  9 2026-12-19T13:05:13+00:00 side_effect_deduplicated system   {"key":"c1:call_2_0"}
 10 2026-12-19T13:05:13+00:00 run_finished             agent    {"output":"Finished working INV-1001."}
chain: OK
```

(`args` shortened here; the outbox has one row.)

## Slack setup

1. Create an app at api.slack.com/apps, "From scratch".
2. **Socket Mode**: turn it on. Create an app-level token with the `connections:write`
   scope. That is `SLACK_APP_TOKEN` (`xapp-...`).
3. **Interactivity & Shortcuts**: turn on. With Socket Mode no request URL is needed.
4. **OAuth & Permissions**: add the bot scope `chat:write`. Install to the workspace.
   The Bot User OAuth Token is `SLACK_BOT_TOKEN` (`xoxb-...`).
5. Invite the bot to a channel (`/invite @yourbot`). Its ID (channel details, bottom)
   is `SLACK_CHANNEL_ID`.
6. Collect the member IDs of the people allowed to approve (profile, "Copy member ID").
   Comma-separated, that is `SLACK_APPROVER_IDS`.
7. Run it:

```bash
cp .env.example .env    # fill in the four Slack values
set -a; source .env; set +a
uv run gate serve &                       # listens for button clicks
uv run gate run --invoice INV-1001        # posts the request to the channel
```

Four variables, not three: the bot needs a channel to post to. The listener and the
`run` command both read `SLACK_CHANNEL_ID`.

None of this was run against a real Slack workspace (no token on the build machine).
The click handler is tested with a fake client, and the Bolt wiring was checked offline
(two listeners register on an `App` with token verification turned off). Treat the
first live run as untested.

## Real model

```bash
uv sync --extra live
export AGENT_MODEL=live ANTHROPIC_API_KEY=...
uv run gate run --invoice INV-1002
```

The model sees the four tool schemas in `tools.py` and the system prompt in `graph.py`.
Nothing else changes: the gate, the policy and the idempotency rules sit outside the
model and do not trust it.

## The trajectory gate in CI

Every pull request replays the 28 recorded runs in `evals/cases/` with
[trajeval](https://github.com/aman99dex/trajectory-eval-gate) and fails the check if
the agent's path changes or a rule in `trajeval.toml` breaks
(`.github/workflows/trajectory-gate.yml`). The rule that matters most:
`send_dunning_email` may only run after an approved interrupt for the same arguments.

Run it locally from a checkout that sits next to the trajeval repo:

```bash
PYTHONPATH=../trajectory-eval-gate/src uv run python -m trajeval replay \
  --cases evals/cases --adapter evals.adapter:run_case
```

Measured on this machine: 28 of 28 cases pass in 7.0 s, with no model calls, because
the replay uses the recorded `model_script`.

To check that the gate catches a real regression, I changed one line of
`needs_approval` in `tools.py` so emails no longer need approval, and replayed:

```
## trajeval: FAIL (10/28 cases passed)
| `overdue-30d-first-reminder` | FAIL | 0/1 | step 8: expected `node approval`, got `node tools` |
**Totals:** 28 cases, 10 passed, 18 failed (18 golden mismatch, 18 invariant violation, 0 adapter error)
```

Exit code 1. The unit tests for the graph would also catch this one; the gate's value
is that it checks every recorded scenario without anyone writing an assertion per case.

## Trajectories for evals

`evals/adapter.py` exposes `run_case(case) -> trajectory` for an external eval
harness. Each case runs to completion in its own temp database.

Case input:

```json
{
  "schema_version": 1,
  "case_id": "paid-before-reminder-approval",
  "input": {"invoice_id": "INV-1001", "mark_paid_before_decision": true},
  "decisions": [{"decision": "approve", "by": "alice"}],
  "model_script": [
    {"content": "", "tool_calls": [{"name": "lookup_invoice", "args": {"invoice_id": "INV-1001"}}]},
    {"content": "", "tool_calls": [{"name": "send_dunning_email", "args": {"invoice_id": "INV-1001", "subject": "...", "body": "..."}}]},
    {"content": "INV-1001 was paid while waiting; no reminder sent."}
  ]
}
```

- `model_script`: a list of model turns. Turn N is returned when the conversation already
  holds N AI messages. Each turn has optional `content` (string) and optional
  `tool_calls` (list of `{"name", "args", "id"?}`; `id` defaults to `call_<turn>_<index>`).
  A turn with no tool calls ends the run. If the script runs out, the run fails with
  `ScriptExhausted`. Ignored when `AGENT_MODEL=live`.
- `input.mark_paid_before_decision` (optional, default false): the customer pays the full
  balance right before the first decision is applied. Exercises re-validation.
- `decisions` answer interrupts in order. Extra decisions are ignored; too few leaves the
  run `paused`.

Trajectory output: steps of type `node` (recorded when a node starts, so the approval
node shows up again after each resume, because it really does run again), `tool_call`
(recorded when the tool function runs, including when it then refuses), `interrupt`
(payload is `{"tool", "args"}` only, so live-model tool call ids do not leak into
comparisons) and `resume`. `final.status` is `paused` if decisions ran out, `failed` on
any exception, `rejected` if any decision was a reject, else `completed`. `usage` sums the
token counts the model reported (zeros for the scripted model).

`evals/cases/` holds 28 cases: approvals, rejections, small credits that skip the gate,
large credits that need it, credits larger than the balance, invoices paid while
waiting, unknown and already-paid invoices, two risky calls in one turn, two risky calls
in separate turns, a model that calls no tools, and a run left paused. Run them all:

```bash
uv run python -m evals.run
```

## Costs

Everything below was measured on the build machine (Windows 11, Python 3.12.10).

| What | Measured |
|---|---|
| Model cost of tests, demo, CI | $0. The scripted model makes no network calls. |
| One full run in-process (`start_run` to pause) | 120 ms median over 20 runs |
| Approve and finish in-process (`decide`) | 117 ms median over 20 runs |
| All 28 eval cases | 7.7 s and 9.8 s in two runs (about 0.3 s each, including a fresh database) |
| Starting one `gate` process | 5.2 to 6.6 s (`gate --help`); 2.2 s of that is imports |
| Full test suite (50 tests) | 46 to 60 s over five runs; the two subprocess tests are about 36 s of it |
| SQLite storage for one demo run | 10 checkpoints, 25,933 bytes of checkpoint data, 20 pending-write rows (3,381 bytes) |
| Database file after 20 completed runs | 983,040 bytes (about 49 KB per run) |
| Approval races | 40 rounds of three threads approving at once: one winner and one email every round |

Checkpoint size grows with the conversation because each checkpoint stores the whole
message list (865 bytes at the first checkpoint, 4,276 at the last in the first demo run).
Long conversations will want pruning or a saver that stores deltas.

**Not measured: live model cost.** There was no API key on the build machine. To measure it:

```bash
uv sync --extra live
AGENT_MODEL=live ANTHROPIC_API_KEY=... uv run --extra live python -m evals.run
```

It prints input and output tokens per case and in total. Multiply by the current
per-token price of the model in `model.py`. Note that with a live model the scripted
decisions may not line up with what the model actually asks for; read the statuses.

## What broke

The full log with real error output is in [docs/WHAT_BROKE.md](docs/WHAT_BROKE.md).
The ones worth knowing about:

- **Re-validation ran before the replay check.** If the email went out, the process died,
  and the customer then paid, recovery would have said "refused, no email sent" about an
  email that was sent. Caught in review, not by a test. Fixed by checking the idempotency
  key first; there is now a test for that exact sequence.
- **A second `gate approve` on a finished run said "no pending approval"** instead of
  "already approved by alice". The lookup went through the graph's pending interrupt,
  which a finished run does not have.
- **Reusing a `--thread-id` would have continued an old conversation** and mixed two runs
  in one audit trail. Now refused.
- **The Slack handler only caught one error type**, so some failures would have shown the
  clicker nothing.
- **Process startup is 5 to 7 seconds on this machine**, which makes the subprocess tests
  most of the suite's run time.

No bugs were found in LangGraph or LangChain.

## Decisions

One short record per decision in [docs/adr/](docs/adr/):
SQLite checkpointer (0001), LangGraph interrupt instead of Temporal (0002), idempotency
key (0003), Socket Mode (0004), hash-chained audit (0005), scripted model (0006),
re-checking the invoice when the approved action runs (0007).

## Known limits

- One SQLite writer at a time. Fine for one gate, not for hundreds of concurrent runs
  (ADR 0001).
- Exactly-once covers our own database. A real email provider would need the idempotency
  key passed through (ADR 0003).
- The audit chain detects edits, not truncation of the newest rows, and not a rewrite by
  someone who can recompute every hash. Publishing the head hash elsewhere would cover
  both (ADR 0005).
- Rejecting from Slack records the reason "rejected in Slack". A typed reason needs a
  modal (`views.open`). The CLI takes `--reason`.
- No reminder or escalation when a request sits unanswered.
- The CLI trusts `--by`. Whoever can run `gate` against the database file can approve.
  Slack checks the clicker against `SLACK_APPROVER_IDS`.

## Layout

```
src/agent_approval_gate/
  graph.py      the state machine: agent, approval (interrupt), tools
  tools.py      tool schemas, needs_approval policy, idempotent risky tools
  runner.py     start_run, decide (compare-and-set), resume (crash recovery)
  db.py         schema, fixture, transactions, approvals, audit hash chain
  model.py      ScriptedModel and the opt-in live model
  slack_app.py  Block Kit message, click handler, Socket Mode listener
  cli.py        the `gate` command
evals/          adapter.py (trajectory contract), run.py, 28 cases
tests/          50 tests, no network
docs/           adr/, WHAT_BROKE.md
LEARN.md        the whole project explained from zero
```

## Related projects

- [durable-agent-team](https://github.com/aman99dex/durable-agent-team): agents that survive crashes, on Temporal and LangGraph
- [agent-code-sandbox](https://github.com/aman99dex/agent-code-sandbox): run AI-generated Python safely in gVisor
- [trajectory-eval-gate](https://github.com/aman99dex/trajectory-eval-gate): CI checks for an agent's tool calls

## License

[MIT](LICENSE).
