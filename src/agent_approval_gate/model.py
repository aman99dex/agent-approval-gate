"""The two models: a deterministic scripted one (default) and a live one (opt-in)."""

import os

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from .tools import SCHEMAS

LIVE_MODEL = "claude-sonnet-5-5"


class ScriptExhausted(RuntimeError):
    pass


class ScriptedModel(BaseChatModel):
    """Replays a pre-written list of model turns.

    Script shape: [{"content": str, "tool_calls": [{"name", "args", "id"?}]}, ...].
    Turn N of the script answers when the conversation already holds N AI messages,
    so the model has no hidden counter: a fresh process replays the same turn.
    """

    script: list[dict]

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        turn = sum(isinstance(m, AIMessage) for m in messages)
        if turn >= len(self.script):
            raise ScriptExhausted(f"script has {len(self.script)} turns, model asked for turn {turn}")
        step = self.script[turn]
        calls = [
            {"name": c["name"], "args": c.get("args", {}), "id": c.get("id", f"call_{turn}_{i}")}
            for i, c in enumerate(step.get("tool_calls", []))
        ]
        message = AIMessage(content=step.get("content", ""), tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])


def live_model():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("AGENT_MODEL=live needs ANTHROPIC_API_KEY")
    from langchain_anthropic import ChatAnthropic  # optional extra: uv sync --extra live

    return ChatAnthropic(model=LIVE_MODEL).bind_tools(SCHEMAS)


def use_live() -> bool:
    return os.environ.get("AGENT_MODEL") == "live"


def default_script(invoice_id: str) -> list[dict]:
    """The demo run: read the invoice, read its payments, ask to send one reminder."""
    return [
        {"tool_calls": [{"name": "lookup_invoice", "args": {"invoice_id": invoice_id}}]},
        {"tool_calls": [{"name": "get_payment_history", "args": {"invoice_id": invoice_id}}]},
        {"tool_calls": [{"name": "send_dunning_email", "args": {
            "invoice_id": invoice_id,
            "subject": f"Reminder: invoice {invoice_id} is past due",
            "body": f"Hello, our records show invoice {invoice_id} is past due. "
                    "Please arrange payment or reply if you think this is a mistake.",
        }}]},
        {"content": f"Finished working {invoice_id}."},
    ]
