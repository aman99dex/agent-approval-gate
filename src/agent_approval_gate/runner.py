"""Start, decide, and recover runs. Every function opens its own connections, so any
process (CLI, Slack listener, test) can pick up any thread from the checkpoint."""

import uuid
from dataclasses import dataclass

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from . import db
from .graph import open_graph


class GateError(Exception):
    pass


class AlreadyDecided(GateError):
    pass


@dataclass
class Outcome:
    thread_id: str
    status: str  # "paused" or "finished"
    pending: dict | None = None  # interrupt payload when paused
    output: str | None = None  # final model text when finished


def _cfg(thread_id):
    return {"configurable": {"thread_id": thread_id}}


def _drive(graph, db_path, thread_id, inp, steps=None) -> Outcome:
    """Run the graph until it pauses or ends. Records node/tool_call steps if asked."""
    for mode, chunk in graph.stream(inp, _cfg(thread_id), stream_mode=["tasks", "custom"]):
        if steps is None:
            continue
        if mode == "tasks" and "input" in chunk:  # a task-start event
            steps.append({"type": "node", "name": chunk["name"]})
        elif mode == "custom":
            steps.append(chunk)
    snap = graph.get_state(_cfg(thread_id))
    if snap.interrupts:
        return Outcome(thread_id, "paused", pending=snap.interrupts[0].value)
    output = snap.values["messages"][-1].text
    with db.connect(db_path) as conn, db.tx(conn):
        db.audit(conn, thread_id, "run_finished", "agent", {"output": output})
    return Outcome(thread_id, "finished", output=output)


def start_run(db_path, invoice_id, script, thread_id=None, steps=None) -> Outcome:
    """script=None means the live model."""
    thread_id = thread_id or f"run-{uuid.uuid4().hex[:8]}"
    inp = {"messages": [HumanMessage(f"Work overdue invoice {invoice_id}.")], "script": script}
    with open_graph(db_path) as graph:
        if graph.get_state(_cfg(thread_id)).values:
            raise GateError(f"thread {thread_id} already exists")
        with db.connect(db_path) as conn, db.tx(conn):
            db.audit(conn, thread_id, "run_started", "cli",
                     {"invoice_id": invoice_id, "model": "live" if script is None else "scripted"})
        return _drive(graph, db_path, thread_id, inp, steps)


def decide(db_path, thread_id, decision, by, reason=None, tool_call_id=None, steps=None) -> Outcome:
    """Answer the pending approval and run on to the next pause or the end.

    The UPDATE ... WHERE status='pending' in record_decision is the lock: of two
    clicks, exactly one wins and resumes; the other gets AlreadyDecided.
    """
    if decision not in ("approve", "reject"):
        raise GateError(f"decision must be approve or reject, got {decision!r}")
    with open_graph(db_path) as graph:
        snap = graph.get_state(_cfg(thread_id))
        waiting = {i.value["tool_call_id"]: i for i in snap.interrupts}
        tool_call_id = tool_call_id or next(iter(waiting), None)
        with db.connect(db_path) as conn:
            if tool_call_id is None:  # not waiting: report on the last request instead
                last = conn.execute("SELECT tool_call_id FROM approvals WHERE thread_id = ?"
                                    " ORDER BY rowid DESC LIMIT 1", (thread_id,)).fetchone()
                tool_call_id = last and last["tool_call_id"]
            row = db.get_approval(conn, thread_id, tool_call_id) if tool_call_id else None
            if row is None:
                raise GateError(f"no pending approval for thread {thread_id}")
            if row["status"] == "pending" and tool_call_id not in waiting:
                raise GateError(f"thread {thread_id} is not paused on this request; run `gate resume`")
            if not db.record_decision(conn, thread_id, tool_call_id, decision, by, reason):
                row = db.get_approval(conn, thread_id, tool_call_id)
                raise AlreadyDecided(f"already {row['status']} by {row['decided_by']} at {row['decided_at']}")
        value = {"decision": decision, "by": by, "reason": reason}
        return _drive(graph, db_path, thread_id,
                      Command(resume={waiting[tool_call_id].id: value}), steps)


def resume(db_path, thread_id) -> Outcome:
    """Crash recovery: finish a run whose process died after a decision was recorded."""
    with open_graph(db_path) as graph:
        snap = graph.get_state(_cfg(thread_id))
        if snap.interrupts:
            intr = snap.interrupts[0]
            with db.connect(db_path) as conn:
                row = db.get_approval(conn, thread_id, intr.value["tool_call_id"])
            if row["status"] == "pending":
                raise GateError(f"thread {thread_id} is still waiting for a human")
            value = {"decision": "approve" if row["status"] == "approved" else "reject",
                     "by": row["decided_by"], "reason": row["reason"]}
            return _drive(graph, db_path, thread_id, Command(resume={intr.id: value}))
        if snap.next:  # died mid-node: re-run it from the last checkpoint
            return _drive(graph, db_path, thread_id, None)
        raise GateError(f"thread {thread_id} has nothing to resume")


def pending(db_path) -> list:
    with db.connect(db_path) as conn:
        return conn.execute(
            "SELECT * FROM approvals WHERE status = 'pending' ORDER BY requested_at"
        ).fetchall()
