# 0001. SQLite checkpointer instead of Postgres

## Context
The run must survive the process exiting and be picked up later by a different
process. That needs the graph state on disk. LangGraph ships savers for SQLite and
Postgres. The project has to run on a laptop and in CI with nothing else installed.

## Decision
Use `SqliteSaver` from `langgraph-checkpoint-sqlite`, in the same SQLite file as the
app tables (invoices, outbox, approvals, audit). One `--db` path, one file.

## Alternatives rejected
- **Postgres saver.** Correct choice for many workers on many machines, but needs a
  running server (Docker was not available here) and adds setup to every test run.
- **In-memory saver.** Dies with the process, so it cannot prove resume-in-another-process.
- **Separate SQLite files for checkpoints and app data.** Two paths to configure and
  nothing gained; SQLite handles several connections to one file with WAL on.

## Consequences
- `pytest` needs no services; each test gets its own temp file.
- One writer at a time. Fine for one approval gate; not fine for hundreds of
  concurrent runs. Swapping to `PostgresSaver` changes `open_graph()` and `db.connect()`
  only; the graph code does not know which saver it has.
- Every checkpoint stores the full state, so storage grows with conversation length
  (measured: 10 checkpoints, about 26 KB of checkpoint data for the demo run).
