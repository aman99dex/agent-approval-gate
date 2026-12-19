"""The state machine: agent -> (approval) -> tools -> agent, until the model stops calling tools."""

import sqlite3
from contextlib import contextmanager
from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from . import db, tools
from .model import ScriptedModel, live_model

SYSTEM = (
    "You are an accounts-receivable collections agent. Work the overdue invoice you are given: "
    "look it up, check its payment history, then decide whether to send a payment reminder or "
    "apply a credit. Risky actions go to a human for approval; if one is rejected, do not retry "
    "it. Finish with a one-paragraph summary of what you did."
)


def merge(old: dict, new: dict) -> dict:
    return {**old, **new}


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    script: list[dict] | None  # None means the live model
    decisions: Annotated[dict, merge]  # tool_call_id -> {"decision", "by", "reason"}


def build(db_path):
    def agent(state: State):
        script = state.get("script")
        model = ScriptedModel(script=script) if script is not None else live_model()
        return {"messages": [model.invoke([SystemMessage(SYSTEM), *state["messages"]])]}

    def route(state: State):
        calls = state["messages"][-1].tool_calls
        if not calls:
            return END
        if any(tools.needs_approval(c["name"], c["args"]) for c in calls):
            return "approval"
        return "tools"

    def approval(state: State, config):
        # LangGraph re-runs this whole function on every resume. Everything before
        # interrupt() must be safe to repeat: request_approval is INSERT OR IGNORE.
        thread_id = config["configurable"]["thread_id"]
        decisions = {}
        for call in state["messages"][-1].tool_calls:
            if not tools.needs_approval(call["name"], call["args"]):
                continue
            with db.connect(db_path) as conn:
                summary = tools.describe(conn, call["name"], call["args"])
                db.request_approval(conn, thread_id, call, summary)
            decisions[call["id"]] = interrupt({
                "tool_call_id": call["id"], "tool": call["name"],
                "args": call["args"], "summary": summary,
            })
        return {"decisions": decisions}

    def run_tools(state: State, config):
        thread_id = config["configurable"]["thread_id"]
        decisions = state.get("decisions") or {}
        write = get_stream_writer()
        results = []
        with db.connect(db_path) as conn:
            for call in state["messages"][-1].tool_calls:
                d = decisions.get(call["id"])
                if tools.needs_approval(call["name"], call["args"]) and (
                    d is None or d["decision"] != "approve"  # fail closed
                ):
                    by = d["by"] if d else "nobody"
                    reason = (d or {}).get("reason") or "no reason given"
                    text = f"rejected by {by}: {reason}. The action was not taken."
                else:
                    write({"type": "tool_call", "name": call["name"], "args": call["args"]})
                    text = tools.execute(conn, call, thread_id)
                results.append(ToolMessage(text, tool_call_id=call["id"], name=call["name"]))
        return {"messages": results}

    g = StateGraph(State)
    g.add_node("agent", agent)
    g.add_node("approval", approval)
    g.add_node("tools", run_tools)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", route, ["approval", "tools", END])
    g.add_edge("approval", "tools")
    g.add_edge("tools", "agent")
    return g


@contextmanager
def open_graph(db_path):
    """A compiled graph whose checkpoints live in db_path. One per operation."""
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
    try:
        yield build(db_path).compile(checkpointer=SqliteSaver(conn))
    finally:
        conn.close()
