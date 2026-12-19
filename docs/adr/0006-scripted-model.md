# 0006. Scripted model by default, live model opt-in

## Context
Tests, CI, the demo and the eval cases must be deterministic and free, and there is no
API key on this machine. The agent still needs to behave like a tool-calling model.

## Decision
`ScriptedModel(BaseChatModel)` replays a list of turns
(`[{"content", "tool_calls": [{"name", "args", "id"?}]}]`). It picks turn N by
counting the AI messages already in the conversation, so it has no counter of its own
and a fresh process replays the same turn. The script is stored in the graph state, so
it travels with the checkpoint. `AGENT_MODEL=live` plus `ANTHROPIC_API_KEY` switches
to `ChatAnthropic(model="claude-sonnet-5-5")` with the same tool schemas.

## Alternatives rejected
- **langchain-core's `FakeMessagesListChatModel`.** Keeps an internal index `i`, so a
  new process starts again at response 0. That breaks resume-in-another-process.
- **Mocking the HTTP client.** Tests the SDK, not the agent.
- **Recorded live responses (cassettes).** Needs a key to record and goes stale when the
  prompt changes.

## Consequences
- The tests prove the gate, the checkpoints and the side-effect rules. They prove
  nothing about whether a real model picks good actions; that is what the trajectory
  eval cases are for, run with `AGENT_MODEL=live`.
- The script is copied into every checkpoint (about 400 bytes in the demo). Live runs
  store `None`.
