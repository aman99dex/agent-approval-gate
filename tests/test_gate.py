import pytest

from agent_approval_gate import db, runner
from agent_approval_gate.tools import needs_approval

from conftest import credit_script, email_script, messages, rows


def test_policy():
    assert not needs_approval("lookup_invoice", {"invoice_id": "INV-1001"})
    assert not needs_approval("get_payment_history", {"invoice_id": "INV-1001"})
    assert needs_approval("send_dunning_email", {})
    assert not needs_approval("apply_credit", {"amount": 100})  # at threshold: no
    assert needs_approval("apply_credit", {"amount": 100.01})
    assert needs_approval("apply_credit", {"amount": "lots"})  # unparseable: fail closed
    assert needs_approval("delete_customer", {})  # unknown tool: fail closed


def test_approve_sends_one_email(db_path):
    out = runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    assert out.status == "paused"
    assert out.pending["tool"] == "send_dunning_email"
    assert rows(db_path, "SELECT * FROM outbox") == []  # nothing sent while waiting

    out = runner.decide(db_path, "t1", "approve", by="alice")
    assert out.status == "finished"
    sent = rows(db_path, "SELECT * FROM outbox")
    assert len(sent) == 1 and sent[0]["to_email"] == "billing@acme.test"
    assert sent[0]["idempotency_key"] == "t1:call_1_0"


def test_reject_skips_tool_and_tells_model(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    out = runner.decide(db_path, "t1", "reject", by="bob", reason="customer is on a payment plan")
    assert out.status == "finished"
    assert rows(db_path, "SELECT * FROM outbox") == []
    tool_msg = messages(db_path, "t1")[-2]
    assert tool_msg.type == "tool"
    assert tool_msg.content == "rejected by bob: customer is on a payment plan. The action was not taken."
    events = [r["event"] for r in rows(db_path, "SELECT event FROM audit WHERE thread_id='t1'")]
    assert "rejected" in events and "side_effect_executed" not in events
    assert events[-1] == "run_finished"


def test_small_credit_needs_no_approval(db_path):
    out = runner.start_run(db_path, "INV-1002", credit_script(40), thread_id="t1")
    assert out.status == "finished"
    assert rows(db_path, "SELECT balance_cents FROM invoices WHERE id='INV-1002'")[0][0] == 340000 - 4000


def test_large_credit_needs_approval(db_path):
    out = runner.start_run(db_path, "INV-1002", credit_script(250), thread_id="t1")
    assert out.status == "paused" and out.pending["tool"] == "apply_credit"
    runner.decide(db_path, "t1", "approve", by="alice")
    assert rows(db_path, "SELECT balance_cents FROM invoices WHERE id='INV-1002'")[0][0] == 340000 - 25000


def test_paid_while_waiting_is_refused(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    with db.connect(db_path) as conn:
        db.record_payment(conn, "INV-1001")  # customer pays while the request sits in Slack
    runner.decide(db_path, "t1", "approve", by="alice")
    assert rows(db_path, "SELECT * FROM outbox") == []
    assert messages(db_path, "t1")[-2].content.startswith("refused: INV-1001 is now paid")
    assert rows(db_path, "SELECT 1 FROM audit WHERE event='side_effect_refused'")


def test_double_approve_sends_once(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    runner.decide(db_path, "t1", "approve", by="alice")
    with pytest.raises(runner.AlreadyDecided, match="approved by alice"):
        runner.decide(db_path, "t1", "approve", by="bob")
    # Same, but the second click names the exact request (as Slack buttons do).
    with pytest.raises(runner.AlreadyDecided):
        runner.decide(db_path, "t1", "approve", by="bob", tool_call_id="call_1_0")
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1


def test_crash_after_decision_before_resume(db_path, monkeypatch):
    """Decision is stored, then the process dies before the graph moves."""
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")

    def crash(*a, **k):
        raise SystemExit("power cut")

    monkeypatch.setattr(runner, "_drive", crash)
    with pytest.raises(SystemExit):
        runner.decide(db_path, "t1", "approve", by="alice")
    monkeypatch.undo()

    assert rows(db_path, "SELECT status FROM approvals")[0][0] == "approved"
    assert rows(db_path, "SELECT * FROM outbox") == []
    with pytest.raises(runner.AlreadyDecided):  # a retry click cannot double-decide
        runner.decide(db_path, "t1", "approve", by="bob")
    out = runner.resume(db_path, "t1")  # recovery uses the stored decision
    assert out.status == "finished"
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1


def test_two_risky_calls_in_one_turn(db_path):
    script = [
        {"tool_calls": [
            {"name": "apply_credit", "args": {"invoice_id": "INV-1002", "amount": 200, "reason": "x"}},
            {"name": "send_dunning_email", "args": {"invoice_id": "INV-1002", "subject": "s", "body": "b"}},
        ]},
        {"content": "done"},
    ]
    out = runner.start_run(db_path, "INV-1002", script, thread_id="t1")
    assert out.pending["tool"] == "apply_credit"
    out = runner.decide(db_path, "t1", "approve", by="alice")
    assert out.status == "paused" and out.pending["tool"] == "send_dunning_email"
    assert rows(db_path, "SELECT * FROM credits") == []  # nothing runs until both are answered
    out = runner.decide(db_path, "t1", "reject", by="bob", reason="no")
    assert out.status == "finished"
    assert len(rows(db_path, "SELECT * FROM credits")) == 1
    assert rows(db_path, "SELECT * FROM outbox") == []


def test_thread_ids_are_not_reused(db_path):
    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    with pytest.raises(runner.GateError, match="already exists"):
        runner.start_run(db_path, "INV-1002", email_script("INV-1002"), thread_id="t1")


def test_two_simultaneous_approvals(db_path):
    """Two approvers click at the same moment: one wins, one is told, one email."""
    import threading

    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    barrier, results = threading.Barrier(2), []

    def click(who):
        barrier.wait()
        try:
            runner.decide(db_path, "t1", "approve", by=who)
            results.append("won")
        except runner.AlreadyDecided:
            results.append("lost")

    threads = [threading.Thread(target=click, args=(w,)) for w in ("alice", "bob")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["lost", "won"]
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1


def test_replay_after_payment_reports_the_earlier_send(db_path, monkeypatch):
    """Sent, crashed, customer paid, then recovery: report 'already sent', not 'refused'."""
    from agent_approval_gate import tools

    real = tools.IMPLS["send_dunning_email"]

    def send_then_crash(*a):
        real(*a)
        raise RuntimeError("crash after send")

    runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    monkeypatch.setitem(tools.IMPLS, "send_dunning_email", send_then_crash)
    with pytest.raises(RuntimeError):
        runner.decide(db_path, "t1", "approve", by="alice")
    monkeypatch.undo()
    with db.connect(db_path) as conn:
        db.record_payment(conn, "INV-1001")

    runner.resume(db_path, "t1")
    assert messages(db_path, "t1")[-2].content.startswith("already sent")
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1
    assert not rows(db_path, "SELECT 1 FROM audit WHERE event = 'side_effect_refused'")
