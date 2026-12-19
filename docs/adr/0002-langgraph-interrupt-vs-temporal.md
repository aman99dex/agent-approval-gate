# 0002. LangGraph `interrupt()` instead of Temporal

## Context
The workflow has to pause for hours or days, survive restarts, and continue at the
exact step. Temporal is built for that. LangGraph also has it, through checkpoints and
`interrupt()`.

## Decision
Use LangGraph's `interrupt()` inside an `approval` node and `Command(resume=...)` to
continue. The checkpoint is the only durable state of the workflow.

## Alternatives rejected
- **Temporal.** Strong guarantees (durable timers, retries, history replay) but it
  needs a Temporal server and a worker process, and agent code must follow its
  determinism rules. Too much machinery for one pause point.
- **A status column plus a polling loop.** Hand-rolled state machine; the "where was I"
  logic becomes our bug surface.

## Consequences
- LangGraph re-runs the interrupted node from its first line on resume. Anything
  before `interrupt()` must be safe to repeat (see ADR 0003 and LEARN.md).
- No built-in timers. "Escalate if nobody answers in 48 hours" would need a cron job
  that lists `gate pending`. Not built.
- Recovery after a crash is explicit (`gate resume`), not automatic. Temporal would
  retry on its own.
