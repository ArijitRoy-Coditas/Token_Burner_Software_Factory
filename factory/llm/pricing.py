"""Token estimates and cost (SPEC §9.1).

Prices in ``factory.yaml`` are USD per million tokens. When a provider omits
``usage``, tokens are estimated at 4 characters per token.
"""

import json
import math
from typing import Any

from factory.config import ModelConfig

CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    """4 chars ≈ 1 token, rounded up; empty text is 0 tokens."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def _message_text(message: dict[str, Any]) -> str:
    parts: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif content is not None:
        parts.append(json.dumps(content, ensure_ascii=False))
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        parts.append(str(function.get("name", "")))
        parts.append(str(function.get("arguments", "")))
    return "".join(parts)


def estimate_prompt_tokens(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
    """Estimated input tokens: message contents, tool calls and tool schemas."""
    text = "".join(_message_text(m) for m in messages)
    if tools:
        text += json.dumps(tools, ensure_ascii=False)
    return estimate_tokens(text)


def estimate_completion_tokens(message: dict[str, Any]) -> int:
    """Estimated output tokens of one assistant message."""
    return estimate_tokens(_message_text(message))


def cost_usd(model: ModelConfig, tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * model.price_in + tokens_out * model.price_out) / 1_000_000
