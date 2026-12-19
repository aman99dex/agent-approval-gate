# What broke

A running log kept while building. Each entry: what happened, why, what changed.
Versions: langgraph 1.3.5, langgraph-checkpoint 4.4.1, langgraph-checkpoint-sqlite 3.2.0,
langchain-core 1.9.5, slack-bolt 1.31.2, Python 3.12.10, Windows 11.

## 1. `uv init` defaults did not match the brief

`uv init --package` wrote `requires-python = ">=3.12"` and copied the git author's
name and email into `pyproject.toml`. Changed to `>=3.11` (the code uses nothing newer
than `datetime.UTC`, which is 3.11) and removed the `authors` block so a personal email
does not ship in a public repo.

## 2. The optional extra disappears on the next sync

`uv add --optional live langchain-anthropic` installed the package. The next plain
`uv sync` uninstalled it again, because extras are not installed unless asked for.
Not a bug, but it means the live model only works after `uv sync --extra live` (or
`uv run --extra live ...`). The README says so.

## 3. Re-validation ran before the replay check (logic bug, caught in review)

First version of `send_dunning_email`:

1. load invoice, refuse if it is no longer open
2. insert into `outbox` with the idempotency key

Walk through a crash: the email is inserted, the process dies before LangGraph saves
the checkpoint, the customer pays, then `gate resume` re-runs the tools node. Step 1
now refuses and writes `side_effect_refused`, and the model is told "no email was
sent", which is false. The email went out before the crash.

Fix: look up the idempotency key first (`_replayed` in `tools.py`). A replay reports
the earlier result no matter what changed since. Re-validation only applies to a first
attempt. No test caught this; I found it by reading the code against the crash
scenario. `test_replay_after_payment_reports_the_earlier_send` now covers exactly this
sequence (send, crash, pay, resume).

## 4. A second `gate approve` on a finished run gave the wrong message

Smoke test, real output:

```
$ gate approve run-d1c81222 --by bob
error: no pending approval for thread run-d1c81222
```

The CLI does not pass a tool call id, so `decide()` found the request through the
graph's pending interrupt. A finished graph has none, so it never reached the
"already decided" path. Fix: when nothing is waiting, look up the thread's last
approval row. Now it prints `error: already approved by alice at ...`.

## 5. Reusing a thread id would have continued an old conversation

Found in self-review. `gate run --thread-id demo-1` on a database that already had
`demo-1` would append a new human message to the finished thread and run on from
there, mixing two runs in one audit trail. `start_run` now refuses an existing thread
(`test_thread_ids_are_not_reused`).

## 6. Slack handler only caught one error type

The click handler caught `AlreadyDecided` but not its parent `GateError` (for example
"thread is not paused on this request"). That error would have gone to Bolt's log and
the person who clicked would have seen nothing. It now catches `GateError` and answers
with an ephemeral message.

## 7. Every `gate` process takes 5 to 7 seconds to start on this machine

Measured with PowerShell `Measure-Command`: `gate --help` took 5.20 s, 5.65 s and
6.62 s. `python -X importtime -c "import agent_approval_gate.cli"` reports 2.2 s of
imports (langgraph and langchain-core are most of it). I did not find where the other
few seconds go; antivirus scanning of the venv is a guess, not verified. The two
subprocess tests account for about 36 s of the 46 s suite. In-process, a whole run is
about 120 ms (see README, Costs).

## 8. Tooling: no `time` or `bc` in Git Bash

Timing loops in Git Bash failed (`/usr/bin/time: No such file or directory`,
`bc: command not found`). Used PowerShell `Measure-Command` and Python
`time.perf_counter` instead.

## Assumptions I checked before writing code (none were wrong, listed so you know they were checked)

- `interrupt()` re-runs the node from the top on resume, and multiple `interrupt()`
  calls in one node are matched by order. Confirmed in `langgraph/types.py` and with a
  throwaway script: a node with two interrupts ran three times and got both answers.
- `Command(resume={interrupt_id: value})` targets one interrupt. The id differs per
  interrupt index inside a node.
- `SqliteSaver(conn)` takes a plain `sqlite3.Connection`, turns on WAL, and guards the
  connection with a lock.
- `AIMessage.text` is a property in langchain-core 1.9.5 (it can also be called).
- `stream_mode=["tasks", "custom"]` yields `(mode, chunk)` pairs; a task-start chunk has
  an `input` key, a task-result chunk has `result` and `interrupts`.
- `ChatAnthropic.bind_tools` accepts tool dicts with `name`, `description`,
  `input_schema` unchanged. Checked with `convert_to_anthropic_tool` on all four schemas.

## Upstream bugs found

None. Every problem above was in my code or my setup.

## 9. First CI run failed: `setup-uv@v10` does not exist as a tag

Both workflows failed in 10 seconds on the first push:
`Unable to resolve action astral-sh/setup-uv@v10, unable to find version v10`.
The latest release is v10.4.2, but that project only publishes floating major tags up
to `v7`; newer releases have full version tags only. Looking up "the latest release"
and writing its major number was the wrong assumption. Changed both workflows to
`astral-sh/setup-uv@v7`.
