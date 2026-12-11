"""Opt-in ``models.<name>.nvidia_enable_thinking``: sends NVIDIA NIM's documented
``chat_template_kwargs.enable_thinking`` only when set and only to the official
endpoint. MockTransport only; no network."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tests.llm_helpers import MAIN_KEY, Router, make_client, make_config, ok

NIM = "https://integrate.api.nvidia.com/v1"
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}]
TOOLS = [{"type": "function", "function": {"name": "finish", "parameters": {"type": "object", "properties": {}}}}]


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    monkeypatch.setenv("TEST_NV_KEY", "nv-key-value-1234567890")


def _config(tmp_path: Path, thinking: dict[str, Any], base_url: str = NIM, **extra: Any):
    return make_config(
        tmp_path,
        providers={
            "nv": {"base_url": base_url, "api_key_env": "TEST_NV_KEY"},
            "main": {"base_url": "https://main.test/v1", "api_key_env": "TEST_MAIN_KEY"},
        },
        models={
            "nim": {"provider": "nv", "id": "nvidia/nemotron", "context": 8000, **thinking},
            "nim_plain": {"provider": "nv", "id": "nvidia/nemotron", "context": 8000},
            "other": {"provider": "main", "id": "vendor/large", "context": 8000},
        },
        default={"model": "nim", "fallbacks": []},
        **extra,
    )


def _chat(client, model: str, tools=TOOLS):
    return client.chat(model, list(MESSAGES), tools, "native", "tester", None, task="T1", station="test")


@pytest.mark.parametrize("value", [False, True])
def test_configured_value_is_sent_with_the_tool_payload(tmp_path: Path, value: bool) -> None:
    router = Router(integrate_api_nvidia_com=[ok()])
    with make_client(_config(tmp_path, {"nvidia_enable_thinking": value}), router) as client:
        _chat(client, "nim")
    (body,) = router.bodies()
    assert body["chat_template_kwargs"] == {"enable_thinking": value}
    assert body["tools"] == TOOLS and body["messages"] == MESSAGES and body["model"] == "nvidia/nemotron"
    assert router.requests[0].url == "https://integrate.api.nvidia.com/v1/chat/completions"


def test_unset_sends_nothing_extra_on_nim_and_other_providers(tmp_path: Path) -> None:
    router = Router(integrate_api_nvidia_com=[ok()], main_test=[ok()])
    with make_client(_config(tmp_path, {}), router) as client:
        _chat(client, "nim")
        _chat(client, "other")
    nim_body, other_body = router.bodies()
    assert set(nim_body) == set(other_body) == {"model", "messages", "temperature", "max_tokens", "tools"}


@pytest.mark.parametrize("base_url", [
    "https://main.test/v1",                             # another provider
    "http://integrate.api.nvidia.com/v1",               # not https
    "https://integrate.api.nvidia.com.evil.test/v1",    # look-alike host
    "https://integrate.api.nvidia.com:8443/v1",         # explicit port
    "https://user@integrate.api.nvidia.com/v1",         # credentials in the URL
])
def test_option_on_a_non_nim_provider_fails_config_clearly(tmp_path: Path, base_url: str) -> None:
    with pytest.raises(ValidationError, match="nvidia_enable_thinking is only valid .*integrate.api.nvidia.com"):
        _config(tmp_path, {"nvidia_enable_thinking": False}, base_url=base_url)


def test_cache_keeps_thinking_variants_apart(tmp_path: Path) -> None:
    router = Router(integrate_api_nvidia_com=[ok(content="no-think"), ok(content="plain")])
    config = _config(tmp_path, {"nvidia_enable_thinking": False}, cache={"enabled": True})
    with make_client(config, router) as client:
        first = _chat(client, "nim")
        plain = _chat(client, "nim_plain")       # same model id and prompt, no option
        again = _chat(client, "nim")
    assert (first.content, plain.content, again.content) == ("no-think", "plain", "no-think")
    assert again.cached and len(router.requests) == 2
