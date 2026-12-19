# 0003. Idempotency key = thread id + tool call id, enforced by UNIQUE

## Context
A side effect (email, credit) can be attempted twice: LangGraph re-runs a node after a
crash, and a human can click Approve twice. Neither may send a second email.

## Decision
Every risky tool gets the key `f"{thread_id}:{tool_call_id}"`. The `outbox` and
`credits` tables have `idempotency_key TEXT NOT NULL UNIQUE`. Each risky tool runs in one
`BEGIN IMMEDIATE` transaction: look up the key (replay: report the earlier result and
stop), re-check the invoice, insert, append to the audit chain. Double clicks are
stopped earlier by a compare-and-set on the approvals row (`UPDATE ... WHERE
status = 'pending'`); only the click that changes a row resumes the graph.

## Alternatives rejected
- **Hash of the arguments.** Two identical reminders in two different runs are two
  real emails; an argument hash would merge them.
- **Random UUID per attempt.** A new key on every retry defeats the purpose.
- **Check in Python, no constraint.** Two processes can both pass the check. The
  constraint is what the database guarantees.

## Consequences
- The key must be stable across retries. The tool call id comes from the model's message,
  which is in the checkpoint, so it is.
- This gives exactly-once into our own database. A real email provider would need the
  same key passed on (many accept an idempotency key header) or an outbox worker that
  sends each row once. Not built.
- Measured: 40 runs of three threads approving at the same instant gave exactly one
  winner and one email every time.
