"""Shared helpers for model-client tests: a config and an httpx mock router."""

import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.llm.ratelimit import RateLimiter

MAIN_KEY = "main-key-value-1234567890"
SECOND_KEY = "second-key-value-0987654321"


def make_config(tmp_path: Path, **overrides: Any) -> FactoryConfig:
    raw: dict[str, Any] = {
        "team": "t",
        "home": str(tmp_path / "home"),
        "providers": {
            "main": {"base_url": "https://main.test/v1", "api_key_env": "TEST_MAIN_KEY", "max_concurrent": 2},
            "second": {"base_url": "https://second.test/v1/", "api_key_env": "TEST_SECOND_KEY"},
        },
        "models": {
            "strong": {"provider": "main", "id": "vendor/large", "context": 8000, "price_in": 2.0, "price_out": 10.0},
            "other": {"provider": "second", "id": "vendor2/x", "context": 8000, "max_tokens": 1000},
        },
        "default": {"model": "strong", "fallbacks": ["other"]},
    }
    raw.update(overrides)
    return FactoryConfig.model_validate(raw)


def completion(content: str | None = "hello", tool_calls: list[dict[str, Any]] | None = None,
               usage: dict[str, int] | None = None, finish_reason: str = "stop",
               reasoning: str | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    if reasoning is not None:  # Groq / OpenRouter style separate reasoning field
        message["reasoning"] = reasoning
    body: dict[str, Any] = {"choices": [{"index": 0, "message": message, "finish_reason": finish_reason}]}
    if usage is not None:
        body["usage"] = usage
    return body


Reply = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]


class Router:
    """Scripted replies per host; records every request. The last reply repeats."""

    def __init__(self, **script: list[Reply]):
        self.script = {host.replace("_", "."): list(replies) for host, replies in script.items()}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        replies = self.script[request.url.host]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):  # a fresh copy: a scripted reply may repeat
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)
        return reply(request)

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def ok(**kwargs: Any) -> httpx.Response:
    return httpx.Response(200, json=completion(**kwargs))


def status(code: int, headers: dict[str, str] | None = None, text: str = "error") -> httpx.Response:
    return httpx.Response(code, headers=headers, text=text)


def make_client(config: FactoryConfig, router: Router, sleeps: list[float] | None = None,
                **kwargs: Any) -> LLMClient:
    record = sleeps.append if sleeps is not None else (lambda s: None)
    return LLMClient(
        config,
        transport=httpx.MockTransport(router),
        sleep=record,
        rng=random.Random(0),
        limiter=RateLimiter(sleep=lambda s: None),
        **kwargs,
    )
