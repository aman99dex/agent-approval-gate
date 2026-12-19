from agent_approval_gate import runner
from agent_approval_gate.slack_app import APPROVE, REJECT, handle_action, request_blocks

from conftest import email_script, rows

APPROVERS = {"U_ALICE", "U_BOB"}


class FakeSlack:
    def __init__(self):
        self.calls = []

    def __getattr__(self, method):  # chat_update, chat_postEphemeral, chat_postMessage
        return lambda **kw: self.calls.append((method, kw))


def click(out, user, action_id):
    """The block_actions payload Slack sends when a button is pressed."""
    blocks = request_blocks(out.thread_id, out.pending)
    value = blocks[-1]["elements"][0]["value"]
    return {"user": {"id": user}, "channel": {"id": "C1"},
            "actions": [{"action_id": action_id, "value": value}],
            "message": {"ts": "1700000000.000100", "blocks": blocks}}


def test_approve_click_resumes_and_edits_message(db_path):
    out = runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    slack = FakeSlack()
    handle_action(db_path, APPROVERS, "C1", click(out, "U_ALICE", APPROVE), slack)

    assert len(rows(db_path, "SELECT * FROM outbox")) == 1
    [(method, kw)] = slack.calls
    assert method == "chat_update" and kw["ts"] == "1700000000.000100"
    assert kw["text"] == "Approved by <@U_ALICE>"


def test_second_click_is_politely_refused(db_path):
    out = runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    body = click(out, "U_ALICE", APPROVE)
    handle_action(db_path, APPROVERS, "C1", body, FakeSlack())

    slack = FakeSlack()
    handle_action(db_path, APPROVERS, "C1", click(out, "U_BOB", REJECT), slack)
    [(method, kw)] = slack.calls
    assert method == "chat_postEphemeral" and kw["user"] == "U_BOB"
    assert "already approved by U_ALICE" in kw["text"]
    assert len(rows(db_path, "SELECT * FROM outbox")) == 1


def test_non_approver_cannot_decide(db_path):
    out = runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    slack = FakeSlack()
    handle_action(db_path, APPROVERS, "C1", click(out, "U_MALLORY", APPROVE), slack)
    [(method, kw)] = slack.calls
    assert method == "chat_postEphemeral" and "not on the approver list" in kw["text"]
    assert rows(db_path, "SELECT status FROM approvals")[0][0] == "pending"


def test_reject_click(db_path):
    out = runner.start_run(db_path, "INV-1001", email_script(), thread_id="t1")
    slack = FakeSlack()
    handle_action(db_path, APPROVERS, "C1", click(out, "U_BOB", REJECT), slack)
    assert rows(db_path, "SELECT * FROM outbox") == []
    assert slack.calls[0][1]["text"] == "Rejected by <@U_BOB>"


def test_next_request_is_posted(db_path):
    script = [
        {"tool_calls": [{"name": "send_dunning_email", "args": {"invoice_id": "INV-1005", "subject": "s", "body": "b"}}]},
        {"tool_calls": [{"name": "apply_credit", "args": {"invoice_id": "INV-1005", "amount": 500, "reason": "r"}}]},
        {"content": "done"},
    ]
    out = runner.start_run(db_path, "INV-1005", script, thread_id="t1")
    slack = FakeSlack()
    handle_action(db_path, APPROVERS, "C1", click(out, "U_ALICE", APPROVE), slack)
    assert [m for m, _ in slack.calls] == ["chat_update", "chat_postMessage"]
    assert "Credit $500" in slack.calls[1][1]["text"]
