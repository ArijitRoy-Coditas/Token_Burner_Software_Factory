"""Models page (SPEC §15 Models, §23.8): factory.yaml editing, key safety, test ping,
and runs started from the dashboard getting their key from the secrets file."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from factory import secrets
from factory.config import load_config
from factory.dashboard.app import DashboardContext, context_for, create_app
from factory.events import EventWriter

from tests.gitfix import init_repo
from tests.report_helpers import finished_run

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
GROQ_KEY = "gsk_existingGroqKey1234abcd"
NEW_KEY = "sk-or-v1-newOpenRouterKey9876wxyz"
# Mirrors the real setup: one Groq provider, model gptoss, key only in secrets.env.
CONFIG = """team: token-burner
home: {home}                 # factory_home
providers:
  groq:
    type: openai
    base_url: https://api.groq.com/openai/v1
    api_key_env: FACTORY_GROQ_KEY
    requests_per_minute: 20
    tokens_per_minute: 8000
models:
  gptoss:
    provider: groq
    id: openai/gpt-oss-120b
    context: 131072
    max_tokens: 4096
default:
  model: gptoss
  fallbacks: []
limits:
  run_max_minutes: 90
"""


@dataclass
class Ping:
    model: str
    ok: bool
    detail: str
    duration_ms: int


class FakeClient:
    def __init__(self, ok: bool = True, detail: str = "responded: 'OK'"):
        self.ok, self.detail, self.pinged = ok, detail, []

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def ping(self, model: str) -> Ping:
        self.pinged.append(model)
        return Ping(model, self.ok, self.detail, 12)


class Recorder:
    def __init__(self) -> None:
        self.envs: list[dict[str, str]] = []

    def __call__(self, argv, log, cwd, env):  # noqa: ANN001, ANN204
        self.envs.append(env)

        class P:
            def poll(self) -> None:
                return None
        return P()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("FACTORY_GROQ_KEY", raising=False)
    monkeypatch.delenv("FACTORY_OPENROUTER_KEY", raising=False)
    home = tmp_path / "home"
    finished_run(home)
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(CONFIG.format(home=home), encoding="utf-8")
    secrets_file = tmp_path / "cfgdir" / "secrets.env"
    secrets_file.parent.mkdir()
    secrets_file.write_text(f"# my keys\nFACTORY_GROQ_KEY={GROQ_KEY}\n", encoding="utf-8")
    os.chmod(secrets_file, 0o600)
    fake = FakeClient()
    launcher = Recorder()
    ctx = context_for(cfg, home, port=PORT, secrets_path=secrets_file)
    ctx.cwd = tmp_path
    ctx.client_factory = lambda config: fake
    ctx.launcher = launcher
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 50000))
    return ctx, client, cfg, secrets_file, fake, launcher


def _all_text(*paths: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in paths if p.is_file())


# --- view ----------------------------------------------------------------------


def test_existing_setup_shows_key_set_with_last_four(env) -> None:
    _, client, _, _, _, _ = env
    data = client.get("/api/models").json()
    groq = data["providers"][0]
    assert groq["name"] == "groq" and groq["api_key_env"] == "FACTORY_GROQ_KEY"
    assert groq["key"] == {"set": True, "hint": "…abcd"}
    assert groq["models"] == [{"name": "gptoss", "id": "openai/gpt-oss-120b", "context": 131072,
                               "used_by": ["the default model"], "last_test": None}]
    assert data["default"] == "gptoss" and data["errors"] == []
    assert set(data["presets"]) == {"openrouter", "groq", "nvidia", "xai", "custom"}
    assert data["presets"]["nvidia"]["base_url"] == "https://integrate.api.nvidia.com/v1"
    assert GROQ_KEY not in json.dumps(data)


def test_short_key_shows_only_set(tmp_path: Path) -> None:
    path = tmp_path / "s.env"
    path.write_text("FACTORY_X_KEY=abcdefghij\n", encoding="utf-8")
    secrets.load_file(path)
    assert secrets.key_hint("FACTORY_X_KEY") == {"set": True, "hint": ""}
    assert secrets.key_hint("FACTORY_NOPE_KEY") == {"set": False, "hint": ""}


# --- add provider ----------------------------------------------------------------


def test_add_provider_writes_env_name_only_and_key_to_secrets_file(env) -> None:
    ctx, client, cfg, secrets_file, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json={
        "preset": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": NEW_KEY,
        "models": [{"id": "qwen/qwen3-coder:free", "context": 262144}, {"id": "z-ai/glm-4.5-air:free", "name": "glm"}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["models"] == ["qwen3-coder", "glm"]
    assert NEW_KEY not in resp.text

    raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert raw["providers"]["openrouter"] == {"type": "openai", "base_url": "https://openrouter.ai/api/v1",
                                              "api_key_env": "FACTORY_OPENROUTER_KEY"}
    assert raw["models"]["qwen3-coder"]["id"] == "qwen/qwen3-coder:free"
    assert raw["providers"]["groq"]["tokens_per_minute"] == 8000  # untouched settings kept
    assert raw["limits"]["run_max_minutes"] == 90
    assert raw["default"]["model"] == "gptoss"
    assert NEW_KEY not in cfg.read_text(encoding="utf-8")
    assert Path(str(cfg) + ".bak").read_text(encoding="utf-8") == before
    load_config(cfg, check_env=True)  # valid, and the key is visible to the factory

    text = secrets_file.read_text(encoding="utf-8")
    assert text == f"# my keys\nFACTORY_GROQ_KEY={GROQ_KEY}\nFACTORY_OPENROUTER_KEY={NEW_KEY}\n"
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600

    view = client.get("/api/models").json()
    openrouter = next(p for p in view["providers"] if p["name"] == "openrouter")
    assert openrouter["key"] == {"set": True, "hint": "…wxyz"}
    assert NEW_KEY not in json.dumps(view)
    # nothing else in the dashboard's files holds the key
    assert NEW_KEY not in _all_text(*Path(ctx.home).rglob("*.json*"), *Path(ctx.home).rglob("*.md"))


def test_update_existing_provider_keeps_saved_key(env) -> None:
    _, client, cfg, secrets_file, _, _ = env
    resp = client.post("/api/models/provider", json={
        "preset": "groq", "base_url": "https://api.groq.com/openai/v1",
        "models": [{"id": "moonshotai/kimi-k2-instruct", "name": "kimi", "context": 131072}]})
    assert resp.status_code == 200, resp.text
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert set(raw["models"]) == {"gptoss", "kimi"} and raw["providers"]["groq"]["requests_per_minute"] == 20
    assert secrets_file.read_text(encoding="utf-8") == f"# my keys\nFACTORY_GROQ_KEY={GROQ_KEY}\n"


def test_replacing_a_key_rewrites_its_line_and_fixes_mode(env) -> None:
    _, client, _, secrets_file, _, _ = env
    os.chmod(secrets_file, 0o644)
    resp = client.post("/api/models/provider", json={
        "preset": "groq", "base_url": "https://api.groq.com/openai/v1", "api_key": "gsk_rotatedKey5555zzzz", "models": []})
    assert resp.status_code == 200, resp.text
    assert secrets_file.read_text(encoding="utf-8") == "# my keys\nFACTORY_GROQ_KEY=gsk_rotatedKey5555zzzz\n"
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
    assert secrets.key_hint("FACTORY_GROQ_KEY")["hint"] == "…zzzz"


def test_new_provider_needs_a_key_and_nothing_is_written(env) -> None:
    _, client, cfg, secrets_file, _, _ = env
    before, before_secrets = cfg.read_text(encoding="utf-8"), secrets_file.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json={
        "preset": "xai", "base_url": "https://api.x.ai/v1", "models": [{"id": "grok-code-fast-1"}]})
    assert resp.status_code == 400 and "FACTORY_XAI_KEY" in json.dumps(resp.json())
    assert cfg.read_text(encoding="utf-8") == before
    assert secrets_file.read_text(encoding="utf-8") == before_secrets
    assert not Path(str(cfg) + ".bak").exists()


@pytest.mark.parametrize("bad_key", ["has space inside", "quote'inkey123", "line\nFACTORY_EVIL=1", "short"])
def test_unsafe_key_refused_without_echo(env, bad_key: str) -> None:
    _, client, cfg, secrets_file, _, _ = env
    before, before_secrets = cfg.read_text(encoding="utf-8"), secrets_file.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json={
        "preset": "nvidia", "base_url": "https://integrate.api.nvidia.com/v1", "api_key": bad_key,
        "models": [{"id": "qwen/qwen3-coder-480b-a35b-instruct"}]})
    assert resp.status_code == 400
    assert bad_key not in resp.text
    assert cfg.read_text(encoding="utf-8") == before
    assert secrets_file.read_text(encoding="utf-8") == before_secrets


def test_validation_error_never_echoes_the_body(env) -> None:
    _, client, _, _, _, _ = env
    resp = client.post("/api/models/provider", json={"preset": "openrouter", "api_key": NEW_KEY, "models": "oops"})
    assert resp.status_code == 422
    assert NEW_KEY not in resp.text and "input" not in resp.json()["detail"][0]


@pytest.mark.parametrize("body, message", [
    ({"preset": "custom", "base_url": "https://x.example/v1", "models": [{"id": "m"}]}, "provider name"),
    ({"preset": "custom", "name": "mine", "base_url": "http://evil.example/v1", "models": [{"id": "m"}]}, "base URL"),
    ({"preset": "groq", "base_url": "https://api.groq.com/openai/v1", "models": [{"id": "has space"}]}, "model id"),
])
def test_provider_input_checks(env, body: dict, message: str) -> None:
    _, client, cfg, _, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json=body)
    assert resp.status_code == 400 and message in json.dumps(resp.json())
    assert cfg.read_text(encoding="utf-8") == before


def test_model_name_used_by_other_provider_refused(env) -> None:
    _, client, _, _, _, _ = env
    resp = client.post("/api/models/provider", json={
        "preset": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": NEW_KEY,
        "models": [{"id": "openai/gpt-oss-120b", "name": "gptoss"}]})
    assert resp.status_code == 400 and "already used by provider" in json.dumps(resp.json())


# --- assign -------------------------------------------------------------------------


def test_assign_default_fallbacks_and_roles(env) -> None:
    _, client, cfg, _, _, _ = env
    client.post("/api/models/provider", json={
        "preset": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": NEW_KEY,
        "models": [{"id": "qwen/qwen3-coder:free", "name": "qwen"}]})
    resp = client.post("/api/models/assign", json={
        "default": "qwen", "fallbacks": ["gptoss"], "roles": {"builder": "gptoss", "reviewer": None}})
    assert resp.status_code == 200, resp.text
    raw = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert raw["default"] == {"model": "qwen", "fallbacks": ["gptoss"]}
    assert raw["roles"] == {"builder": {"model": "gptoss"}}
    config = load_config(cfg)
    assert config.model_for_role("builder") == "gptoss" and config.model_for_role("analyst") == "qwen"
    client.post("/api/models/assign", json={"default": "qwen", "roles": {"builder": None}})
    assert "roles" not in yaml.safe_load(cfg.read_text(encoding="utf-8"))


def test_invalid_assign_leaves_config_untouched(env) -> None:
    _, client, cfg, _, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/assign", json={"default": "nope", "roles": {}})
    assert resp.status_code == 400 and "unknown model 'nope'" in json.dumps(resp.json())
    assert cfg.read_text(encoding="utf-8") == before
    assert not Path(str(cfg) + ".bak").exists()
    assert client.post("/api/models/assign", json={"default": "gptoss", "roles": {"boss": "gptoss"}}).status_code == 400


# --- test ping ------------------------------------------------------------------------


def test_ping_endpoint_uses_doctor_ping(env) -> None:
    _, client, _, _, fake, _ = env
    resp = client.post("/api/models/test", json={"model": "gptoss"})
    assert resp.json() == {"model": "gptoss", "ok": True, "detail": "responded: 'OK'", "duration_ms": 12}
    assert fake.pinged == ["gptoss"]
    fake.ok, fake.detail = False, f"HTTP 401 invalid key {GROQ_KEY}"
    failed = client.post("/api/models/test", json={"model": "gptoss"}).json()
    assert failed["ok"] is False and GROQ_KEY not in failed["detail"] and "[REDACTED]" in failed["detail"]
    assert client.post("/api/models/test", json={"model": "missing"}).status_code == 404


def test_ping_without_key_does_not_call_the_model(env) -> None:
    ctx, client, _, secrets_file, fake, _ = env
    secrets_file.write_text("", encoding="utf-8")
    secrets.load_file(secrets_file)
    resp = client.post("/api/models/test", json={"model": "gptoss"}).json()
    assert resp["ok"] is False and "FACTORY_GROQ_KEY is not set" in resp["detail"]
    assert fake.pinged == []


def test_models_posts_follow_loopback_rules(env) -> None:
    _, client, cfg, _, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    body = {"default": "gptoss", "roles": {}}
    assert client.post("/api/models/assign", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/models/assign", content=json.dumps(body),
                       headers={"Content-Type": "text/plain"}).status_code == 403
    assert cfg.read_text(encoding="utf-8") == before


# --- keys reach runs and never logs ----------------------------------------------------


def test_new_run_gets_key_from_secrets_file(env, tmp_path: Path) -> None:
    ctx, client, _, _, _, launcher = env
    assert "FACTORY_GROQ_KEY" not in os.environ
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x\n"})
    resp = client.post("/api/runs", json={"ticket_text": "# T\n\nDo it.\n", "repo_path": str(repo)})
    assert resp.status_code == 200, resp.text
    assert launcher.envs[0]["FACTORY_GROQ_KEY"] == GROQ_KEY
    assert GROQ_KEY not in resp.text
    launch_dir = Path(ctx.home) / "launches" / resp.json()["launch_id"]
    assert GROQ_KEY not in _all_text(*launch_dir.iterdir())


def test_key_saved_after_startup_reaches_the_next_run(env, tmp_path: Path) -> None:
    _, client, _, secrets_file, _, launcher = env
    secrets_file.write_text("", encoding="utf-8")
    secrets.load_file(secrets_file)
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x\n"})
    refused = client.post("/api/runs", json={"ticket_text": "# T\n", "repo_path": str(repo)})
    assert refused.status_code == 400 and "Models page" in refused.json()["detail"]
    client.post("/api/models/provider", json={
        "preset": "groq", "base_url": "https://api.groq.com/openai/v1", "api_key": "gsk_freshKey00001111", "models": []})
    assert client.post("/api/runs", json={"ticket_text": "# T\n", "repo_path": str(repo)}).status_code == 200
    assert launcher.envs[-1]["FACTORY_GROQ_KEY"] == "gsk_freshKey00001111"


def test_loaded_keys_are_redacted_from_events(env) -> None:
    ctx, _, _, _, _, _ = env
    store = finished_run(Path(ctx.home), "20261214-090000-keys-0001")
    EventWriter(store.events_jsonl, store.run_id).emit("error", detail={"reason": f"bad key {GROQ_KEY}"})
    assert GROQ_KEY not in Path(store.events_jsonl).read_text(encoding="utf-8")


def test_child_env_adds_only_named_file_keys(tmp_path: Path) -> None:
    path = tmp_path / "s.env"
    path.write_text("export FACTORY_A_KEY='aaaaaaaaaaaa1111'\nFACTORY_B_KEY=\"bbbbbbbbbbbb2222\"\n", encoding="utf-8")
    assert secrets.load_file(path) == ["FACTORY_A_KEY", "FACTORY_B_KEY"]
    env = secrets.child_env(["FACTORY_A_KEY"], source={"PATH": "/bin"})
    assert env == {"PATH": "/bin", "FACTORY_A_KEY": "aaaaaaaaaaaa1111"}
    assert secrets.get("FACTORY_B_KEY") == "bbbbbbbbbbbb2222"


def test_secrets_dir_created_private(tmp_path: Path) -> None:
    path = tmp_path / "new" / "factory" / "secrets.env"
    secrets.save_key("FACTORY_NEW_KEY", "abcdefgh12345678", path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with pytest.raises(secrets.SecretsFileError):
        secrets.save_key("lower_case", "abcdefgh12345678", path)


def test_context_without_existing_config_dir_is_harmless(tmp_path: Path) -> None:
    ctx = DashboardContext(home=tmp_path, config_path=tmp_path / "factory.yaml", cwd=tmp_path, port=PORT,
                           secrets_path=tmp_path / "none.env")
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 1))
    data = client.get("/api/models").json()
    assert data["providers"] == [] and data["errors"]  # no config yet: shown, not a crash
