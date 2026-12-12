import os
import re
from pathlib import Path

import pytest
import yaml

from factory import secrets
from factory.config import ConfigError, load_config, validate_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "factory.yaml.example"

ONE_MODEL = """
team: solo
providers:
  main:
    base_url: https://api.example.com/v1
    api_key_env: FACTORY_MAIN_KEY
models:
  only: { provider: main, id: "vendor/model", context: 32000 }
default:
  model: only
"""

FAKE = """
team: offline
providers:
  fake: { type: fake }
models:
  m: { provider: fake, id: fake-model, context: 8000 }
default:
  model: m
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "factory.yaml"
    path.write_text(text)
    return path


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_MAIN_KEY", "main-key-value-123")
    monkeypatch.setenv("FACTORY_SECOND_KEY", "second-key-value-456")


def test_example_matches_spec_section_7() -> None:
    spec = (ROOT / "SPEC.md").read_text()
    section = spec[spec.index("## 7. Configuration") :]
    block = re.search(r"```yaml\n(.*?)```", section, re.S)
    assert block is not None
    assert EXAMPLE.read_text() == block.group(1)


def test_example_is_valid_with_keys_set(keys: None) -> None:
    config = load_config(EXAMPLE)
    assert config.team == "agent-grid"
    assert config.providers["second"].type == "openai"
    assert config.models["strong"].max_tokens == 4096
    assert config.models["fast"].max_tokens is None
    assert config.model_for_role("reviewer") == "other"
    assert config.engine_for_role("builder") == "native"
    assert config.limits.max_parallel_agents == 1


def test_example_reports_every_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_MAIN_KEY", raising=False)
    monkeypatch.delenv("FACTORY_SECOND_KEY", raising=False)
    with pytest.raises(ConfigError) as exc:
        load_config(EXAMPLE)
    assert len(exc.value.errors) == 2
    assert any("FACTORY_MAIN_KEY" in e for e in exc.value.errors)
    assert any("FACTORY_SECOND_KEY" in e for e in exc.value.errors)


def test_one_model_without_roles_is_valid(tmp_path: Path, keys: None) -> None:
    config = load_config(write(tmp_path, ONE_MODEL))
    for role in ("mapper", "analyst", "tester", "planner", "builder", "reviewer", "fixer"):
        assert config.model_for_role(role) == "only"  # type: ignore[arg-type]
    assert config.home == Path("./.factory")
    assert config.limits.run_max_tokens == 2_000_000


def test_fake_provider_needs_no_url_or_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("FACTORY_"):
            monkeypatch.delenv(name)
    config = load_config(write(tmp_path, FAKE))
    assert config.providers["fake"].type == "fake"


def test_openai_provider_needs_url_and_key(tmp_path: Path) -> None:
    text = FAKE.replace("fake: { type: fake }", "fake: { type: openai }")
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, text))
    assert exc.value.errors == ["providers.fake: type 'openai' requires base_url and api_key_env"]


def test_all_errors_are_collected(tmp_path: Path, keys: None) -> None:
    raw = yaml.safe_load(ONE_MODEL)
    raw["models"]["ghost"] = {"provider": "nowhere", "id": "x", "context": 1000}
    raw["default"]["fallbacks"] = ["missing"]
    raw["roles"] = {"builder": {"model": "nope"}, "painter": {"model": "only"}}
    raw["limits"] = {"max_parallel_agents": 0}
    raw["sandbox"] = {"mode": "docker"}
    raw["typo_section"] = {}
    config, errors = validate_config(raw)
    assert config is None
    expected = [
        "models.ghost.provider: unknown provider 'nowhere'",
        "default.fallbacks.0: unknown model 'missing'",
        "roles.builder.model: unknown model 'nope'",
        "roles.painter: Extra inputs are not permitted",
        "limits.max_parallel_agents:",
        "sandbox: mode 'docker' requires docker_image",
        "typo_section: Extra inputs are not permitted",
    ]
    for fragment in expected:
        assert any(e.startswith(fragment) for e in errors), (fragment, errors)


def test_github_token_env_is_not_a_config_error(tmp_path: Path, keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """§23.46: `gh auth login` is enough, so an unset run_token_env is not a config
    error (doctor reports which token it found); enabled still needs upstream."""
    monkeypatch.delenv("FACTORY_GH_TOKEN", raising=False)
    raw = yaml.safe_load(ONE_MODEL)
    raw["github"] = {"enabled": True, "upstream": "https://github.com/o/r", "run_token_env": "FACTORY_GH_TOKEN"}
    config, errors = validate_config(raw)
    assert config is not None and errors == []
    assert "FACTORY_GH_TOKEN" not in config.required_env_vars()
    assert "FACTORY_GH_TOKEN" in config.env_var_names()  # still redacted
    raw["github"] = {"enabled": True}
    assert any("requires upstream" in e for e in validate_config(raw)[1])


def test_setup_token_only_checked_when_required(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_GH_SETUP_TOKEN", raising=False)
    raw = yaml.safe_load(ONE_MODEL)
    raw["github"] = {"setup_token_env": "FACTORY_GH_SETUP_TOKEN"}
    assert validate_config(raw)[1] == []
    errors = validate_config(raw, require_setup_token=True)[1]
    assert errors == ["github.setup_token_env: environment variable FACTORY_GH_SETUP_TOKEN is not set"]


def test_unused_provider_key_is_not_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_MAIN_KEY", "main-key-value-123")
    monkeypatch.delenv("FACTORY_SECOND_KEY", raising=False)
    raw = yaml.safe_load(ONE_MODEL)
    raw["providers"]["spare"] = {"base_url": "https://x/v1", "api_key_env": "FACTORY_SECOND_KEY"}
    assert validate_config(raw)[1] == []


def test_validation_never_reads_secret_values(keys: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(name: str) -> str:
        raise AssertionError(f"config read the value of {name}")

    monkeypatch.setattr(secrets, "get", forbidden)
    load_config(EXAMPLE)


def test_loading_registers_env_names_for_redaction(keys: None) -> None:
    load_config(EXAMPLE)
    assert "main-key-value-123" in secrets.redaction_values()


@pytest.mark.parametrize(
    ("text", "fragment"),
    [("team: [unclosed", "invalid YAML"), ("- just\n- a list\n", "top level must be a mapping")],
)
def test_bad_yaml(tmp_path: Path, text: str, fragment: str) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, text))
    assert fragment in exc.value.errors[0]


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.yaml")
    assert "file not found" in exc.value.errors[0]


def test_home_resolves_against_working_directory(tmp_path: Path, keys: None) -> None:
    config = load_config(write(tmp_path, ONE_MODEL))
    assert config.home_path(tmp_path) == (tmp_path / ".factory").resolve()


def test_nvidia_qa_example_matches_the_verified_setup() -> None:
    """The shareable profile behind the verified Todo run (§23.35) loads and keeps its key out."""
    path = ROOT / "factory.nvidia-qa.example.yaml"
    config = load_config(path, check_env=False)
    assert config.models[config.default.model].id == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert config.models["super120"].nvidia_enable_thinking is False
    assert config.qa.enabled and config.qa.hidden_tests == "off" and config.default.fallbacks == []
    assert config.providers["nvidia"].api_key_env == "FACTORY_NVIDIA_KEY"
    assert "nvapi-" not in path.read_text()
