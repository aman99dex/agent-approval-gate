import pytest

from agent_approval_gate import db
from agent_approval_gate.graph import open_graph


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # Tests never talk to a model or Slack, whatever the shell has set.
    for var in ("AGENT_MODEL", "SLACK_BOT_TOKEN", "SLACK_CHANNEL_ID"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "gate.db"
    db.init(path)
    return path


def rows(path, sql, *params):
    with db.connect(path) as conn:
        return conn.execute(sql, params).fetchall()


def messages(path, thread_id):
    with open_graph(path) as graph:
        return graph.get_state({"configurable": {"thread_id": thread_id}}).values["messages"]


def email_script(invoice_id="INV-1001"):
    return [
        {"tool_calls": [{"name": "lookup_invoice", "args": {"invoice_id": invoice_id}}]},
        {"tool_calls": [{"name": "send_dunning_email", "args": {
            "invoice_id": invoice_id, "subject": "Reminder", "body": "Please pay."}}]},
        {"content": "done"},
    ]


def credit_script(amount, invoice_id="INV-1002"):
    return [
        {"tool_calls": [{"name": "apply_credit", "args": {
            "invoice_id": invoice_id, "amount": amount, "reason": "test"}}]},
        {"content": "done"},
    ]
