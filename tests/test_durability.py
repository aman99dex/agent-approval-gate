"""Real process boundaries: each step below is a separate Python process."""

import os
import subprocess
import sys

from agent_approval_gate.graph import open_graph

from conftest import rows

# Process B: approve, but die (no cleanup, no exception handlers) right after the
# email row is committed and before LangGraph can checkpoint the tools node.
CRASH_AFTER_SEND = """
import os, sys
from agent_approval_gate import cli, tools
real = tools.IMPLS["send_dunning_email"]
def send_then_die(*a):
    real(*a)
    os._exit(9)
tools.IMPLS["send_dunning_email"] = send_then_die
cli.main(sys.argv[1:])
"""


def gate(db_path, *args, code=None):
    env = {k: v for k, v in os.environ.items() if k not in ("AGENT_MODEL", "SLACK_BOT_TOKEN")}
    cmd = [sys.executable, "-c", code] if code else [sys.executable, "-m", "agent_approval_gate.cli"]
    return subprocess.run([*cmd, "--db", str(db_path), *args],
                          capture_output=True, text=True, env=env, timeout=120)


def test_pause_in_one_process_resume_in_another(tmp_path):
    db_path = tmp_path / "gate.db"
    a = gate(db_path, "run", "--invoice", "INV-1001", "--thread-id", "t1")
    assert a.returncode == 0, a.stderr
    assert "status:    paused" in a.stdout

    b = gate(db_path, "approve", "t1", "--by", "alice")
    assert b.returncode == 0, b.stderr
    assert "status:    finished" in b.stdout
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1


def test_crash_between_send_and_checkpoint(tmp_path):
    db_path = tmp_path / "gate.db"
    assert gate(db_path, "run", "--invoice", "INV-1001", "--thread-id", "t1").returncode == 0

    b = gate(db_path, "approve", "t1", "--by", "alice", code=CRASH_AFTER_SEND)
    assert b.returncode == 9  # died mid-node
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1  # the email did go out
    with open_graph(db_path) as graph:  # but the checkpoint still says "run tools next"
        assert graph.get_state({"configurable": {"thread_id": "t1"}}).next == ("tools",)

    again = gate(db_path, "approve", "t1", "--by", "bob")  # impatient second click
    assert again.returncode == 2 and "already approved by alice" in again.stderr

    c = gate(db_path, "resume", "t1")  # LangGraph re-runs the tools node from its start
    assert c.returncode == 0, c.stderr
    assert "status:    finished" in c.stdout
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1  # still exactly one email
    events = [r["event"] for r in rows(db_path, "SELECT event FROM audit")]
    assert events.count("side_effect_executed") == 1
    assert events.count("side_effect_deduplicated") == 1
