# 0005. Hash-chained, append-only audit table

## Context
An auditor will ask "who approved this email, and can you prove the log was not edited
afterwards?"

## Decision
One `audit` table. Each row stores `prev_hash` and
`hash = sha256(json([prev_hash, thread_id, ts, event, actor, data]))`. The first row
links to 64 zeros. Triggers abort any `UPDATE` or `DELETE`. `verify_audit()` walks the
table in id order and recomputes every hash. Appends happen inside `BEGIN IMMEDIATE`
so two writers cannot both link to the same previous row.

## Alternatives rejected
- **Plain log table.** Edits leave no trace.
- **Per-thread chains.** Deleting a whole thread's rows would leave every remaining
  chain valid. One global chain makes that visible.
- **External ledger or signing service.** Stronger, but a network dependency.

## Consequences
- Editing any row breaks the chain from that row on (tested).
- Deleting the last N rows is not detected: the shorter chain is still valid. Fix:
  publish the latest hash somewhere you do not control (a Slack message, a daily email).
  Not built.
- Someone with write access to the file can drop the triggers and recompute every hash.
  The chain proves the log is consistent, not that it is the original. Anchoring the head
  hash externally covers this too.
