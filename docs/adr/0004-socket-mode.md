# 0004. Slack Socket Mode instead of HTTP webhooks

## Context
Slack has to tell us when someone clicks Approve. It can POST to a public URL, or we
can open a websocket to Slack (Socket Mode) and receive events over it.

## Decision
Socket Mode via `slack_bolt.adapter.socket_mode.SocketModeHandler`, started by
`gate serve`.

## Alternatives rejected
- **HTTP request URL.** Needs a public HTTPS endpoint (tunnel or deploy) and request
  signature checks. More moving parts for a demo that runs on a laptop.

## Consequences
- No public URL, no inbound firewall rules, no signing secret. Needs an app-level token
  (`xapp-...`) with `connections:write`.
- The handler acks within Slack's 3-second limit, then runs the graph in the same
  thread. With a live model a resume can take longer. The slack_sdk Socket Mode client
  hands each event to a pool of 10 worker threads (`concurrency=10` in
  `slack_sdk/socket_mode/builtin/client.py`), so one slow resume does not block other
  clicks, and two clicks on the same request can really arrive at the same time. That
  is why the approval compare-and-set exists (ADR 0003).
- The click logic (`handle_action`) has no Bolt imports, so it is tested with a fake
  client and never calls Slack.
