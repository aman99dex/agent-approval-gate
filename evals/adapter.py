"""Trajectory adapter: run one eval case to completion in a temp database.

Case fields
  schema_version  1
  case_id         str, also used as the thread id
  input           {"invoice_id": str, "mark_paid_before_decision": bool (optional)}
                  mark_paid_before_decision: the customer pays the full balance right
                  before the first decision is applied (exercises re-validation).
  decisions       [{"decision": "approve"|"reject", "by": str, "reason": str?}, ...]
                  answers interrupts in order; extra decisions are ignored.
  model_script    [{"content": str?, "tool_calls": [{"name", "args", "id"?}]?}, ...]
                  turn N answers when the conversation holds N AI messages; a turn
                  without tool_calls ends the run. Ignored when AGENT_MODEL=live.

final.status: "paused" if decisions ran out; "failed" on any exception; otherwise
"rejected" if any decision was a reject, else "completed".
"""

import tempfile
from pathlib import Path

from agent_approval_gate import db, runner
from agent_approval_gate.graph import open_graph
from agent_approval_gate.model import use_live


def run_case(case: dict) -> dict:
    inp = case["input"]
    invoice_id = inp["invoice_id"]
    script = None if use_live() else case["model_script"]
    steps: list[dict] = []
    status, output = "completed", None
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "case.db"
        db.init(path)
        try:
            out = runner.start_run(path, invoice_id, script, thread_id=case["case_id"], steps=steps)
            for i, d in enumerate(case.get("decisions", [])):
                if out.status != "paused":
                    break
                steps.append(_interrupt_step(out))
                if i == 0 and inp.get("mark_paid_before_decision"):
                    with db.connect(path) as conn:
                        db.record_payment(conn, invoice_id)
                steps.append({"type": "resume", "decision": d["decision"], "by": d["by"]})
                if d["decision"] == "reject":
                    status = "rejected"
                out = runner.decide(path, out.thread_id, d["decision"], d["by"],
                                    d.get("reason"), steps=steps)
            if out.status == "paused":
                steps.append(_interrupt_step(out))
                status = "paused"
            output = out.output
        except Exception as e:  # a failed run is a result, not a crash of the harness
            status, output = "failed", f"{type(e).__name__}: {e}"
        usage = _usage(path, case["case_id"])
    return {
        "schema_version": 1,
        "case_id": case["case_id"],
        "steps": steps,
        "final": {"status": status, "output": output},
        "usage": usage,
    }


def _usage(path, thread_id) -> dict:
    """Token counts the live model reported. Scripted messages carry none, so zeros."""
    with open_graph(path) as graph:
        messages = graph.get_state({"configurable": {"thread_id": thread_id}}).values.get("messages", [])
    metered = [m.usage_metadata for m in messages if getattr(m, "usage_metadata", None)]
    return {"input_tokens": sum(u["input_tokens"] for u in metered),
            "output_tokens": sum(u["output_tokens"] for u in metered),
            "llm_calls": len(metered)}


def _interrupt_step(out) -> dict:
    # Only tool + args: tool_call ids differ between live runs and would break comparisons.
    return {"type": "interrupt", "name": "approval",
            "payload": {"tool": out.pending["tool"], "args": out.pending["args"]}}
