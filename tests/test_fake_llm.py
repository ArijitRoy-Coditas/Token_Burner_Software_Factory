"""FakeLLM (SPEC §9.4) and the fake provider through the real client."""

import json
from pathlib import Path

import pytest

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.llm.fake import MINIMAL_OUTPUTS, FakeLLM
from factory.models import ROLE_OUTPUT_MODELS

FINISH_TOOL = [{"type": "function", "function": {"name": "finish", "parameters": {"type": "object"}}}]


def _fake_config(tmp_path: Path, scenario: str | None = "smoke") -> FactoryConfig:
    provider: dict = {"type": "fake"}
    if scenario:
        provider["scenario"] = scenario
    return FactoryConfig.model_validate({
        "team": "t",
        "home": str(tmp_path / "home"),
        "providers": {"fake": provider},
        "models": {"m": {"provider": "fake", "id": "fake-model", "context": 8000, "price_in": 1.0}},
        "default": {"model": "m"},
    })


def test_minimal_outputs_cover_every_role() -> None:
    assert MINIMAL_OUTPUTS.keys() == ROLE_OUTPUT_MODELS.keys()


@pytest.mark.parametrize("role", sorted(ROLE_OUTPUT_MODELS))
def test_minimal_output_is_valid_for_role(role: str) -> None:
    ROLE_OUTPUT_MODELS[role].model_validate(MINIMAL_OUTPUTS[role])


def test_scripted_reply_then_default_finish() -> None:
    fake = FakeLLM("smoke")
    first, usage = fake.reply("builder", [], FINISH_TOOL)
    assert first["tool_calls"][0]["function"]["name"] == "read_file"
    assert json.loads(first["tool_calls"][0]["function"]["arguments"]) == {"path": "src/app.py"}
    assert usage == {"prompt_tokens": 120, "completion_tokens": 15}
    second, usage = fake.reply("builder", [], FINISH_TOOL)  # no builder-2.json
    assert second["tool_calls"][0]["function"]["name"] == "finish"
    assert usage is None


def test_counters_are_per_role(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "reviewer-1.json").write_text('{"content": "scripted"}')
    fake = FakeLLM("s", root=tmp_path)
    fake.reply("builder", [], FINISH_TOOL)
    message, _ = fake.reply("reviewer", [], FINISH_TOOL)
    assert message["content"] == "scripted"


def test_no_tools_returns_text() -> None:
    message, _ = FakeLLM(None).reply("ping", [], None)
    assert message == {"role": "assistant", "content": "OK"}


def test_bad_fixture_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "builder-1.json").write_text('{"contnet": "typo"}')
    with pytest.raises(ValueError):
        FakeLLM("s", root=tmp_path).reply("builder", [], FINISH_TOOL)


def test_fake_provider_through_client(tmp_path: Path) -> None:
    with LLMClient(_fake_config(tmp_path)) as client:
        first = client.chat("m", [{"role": "user", "content": "go"}], FINISH_TOOL, "native", "builder", None)
        second = client.chat("m", [{"role": "user", "content": "go"}], FINISH_TOOL, "native", "builder", None)
        ping = client.ping("m")
    assert first.tool_calls[0].name == "read_file" and first.tokens_in == 120 and not first.estimated
    assert first.cost_usd == pytest.approx(120 / 1_000_000)
    assert second.tool_calls[0].name == "finish" and second.estimated
    output = ROLE_OUTPUT_MODELS["builder"].model_validate_json(second.tool_calls[0].arguments)
    assert output.status == "done"
    assert ping.ok


def test_fake_provider_needs_no_url_or_key(tmp_path: Path) -> None:
    config = _fake_config(tmp_path, scenario=None)
    assert config.providers["fake"].base_url is None


def test_scenario_only_for_fake_and_safe_name() -> None:
    from factory.config import ProviderConfig

    with pytest.raises(ValueError):
        ProviderConfig.model_validate({"base_url": "https://x", "api_key_env": "K", "scenario": "s"})
    with pytest.raises(ValueError):
        ProviderConfig.model_validate({"type": "fake", "scenario": "../etc"})
