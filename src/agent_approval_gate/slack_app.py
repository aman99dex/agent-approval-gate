"""Slack approval buttons over Socket Mode (outbound websocket, no public URL)."""

import json
import os

from . import runner

APPROVE, REJECT = "gate_approve", "gate_reject"


def request_blocks(thread_id: str, payload: dict) -> list[dict]:
    value = json.dumps({"thread_id": thread_id, "tool_call_id": payload["tool_call_id"]})
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text":
            f"*Approval needed* (run `{thread_id}`)\n{payload['summary']}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text":
            f"```{json.dumps(payload['args'], indent=2)}```"}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": APPROVE, "style": "primary", "value": value,
             "text": {"type": "plain_text", "text": "Approve"}},
            {"type": "button", "action_id": REJECT, "style": "danger", "value": value,
             "text": {"type": "plain_text", "text": "Reject"}},
        ]},
    ]


def post_request(client, channel: str, thread_id: str, payload: dict) -> None:
    client.chat_postMessage(channel=channel, text=f"Approval needed: {payload['summary']}",
                            blocks=request_blocks(thread_id, payload))


def handle_action(db_path, approvers: set[str], channel: str, body: dict, client) -> None:
    """One button click. Kept free of Bolt so tests can call it with a fake client."""
    user = body["user"]["id"]
    action = body["actions"][0]
    ref = json.loads(action["value"])
    decision = "approve" if action["action_id"] == APPROVE else "reject"
    where = {"channel": body["channel"]["id"]}

    if user not in approvers:
        client.chat_postEphemeral(**where, user=user,
                                  text="You are not on the approver list for this gate.")
        return
    reason = None if decision == "approve" else "rejected in Slack"
    try:
        outcome = runner.decide(db_path, ref["thread_id"], decision, by=user, reason=reason,
                                tool_call_id=ref["tool_call_id"])
    except runner.GateError as e:  # includes AlreadyDecided
        client.chat_postEphemeral(**where, user=user, text=f"Nothing changed: {e}.")
        return

    verb = "Approved" if decision == "approve" else "Rejected"
    summary = body["message"]["blocks"][0]["text"]["text"]
    client.chat_update(**where, ts=body["message"]["ts"], text=f"{verb} by <@{user}>", blocks=[
        {"type": "section", "text": {"type": "mrkdwn", "text": summary}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*{verb}* by <@{user}>"}]},
    ])
    if outcome.status == "paused":  # the agent asked for another risky action
        post_request(client, channel, outcome.thread_id, outcome.pending)


def serve(db_path) -> None:
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    approvers = {u.strip() for u in os.environ.get("SLACK_APPROVER_IDS", "").split(",") if u.strip()}
    channel = os.environ["SLACK_CHANNEL_ID"]
    app = App(token=os.environ["SLACK_BOT_TOKEN"])

    @app.action(APPROVE)
    @app.action(REJECT)
    def on_click(ack, body, client):
        ack()  # Slack wants an answer within 3 seconds; the work happens after.
        handle_action(db_path, approvers, channel, body, client)

    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
