"""Models page edit / delete / fetch / test-on-save (SPEC §15 Models, §23.10)."""

import json
import os
import stat
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from factory import secrets
from factory.config import load_config
from factory.dashboard.app import context_for, create_app
from factory.llm.client import LLMClient, ModelListError
from llm_helpers import MAIN_KEY, make_config

from tests.report_helpers import finished_run

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
GROQ_KEY = "gsk_existingGroqKey1234abcd"
OR_KEY = "sk-or-v1-openRouterKey9876wxyz"
CONFIG = """team: token-burner
home: {home}
providers:
  groq:
    type: openai
    base_url: https://api.groq.com/openai/v1
    api_key_env: FACTORY_GROQ_KEY
    tokens_per_minute: 8000
  openrouter:
    type: openai
    base_url: https://openrouter.ai/api/v1
    api_key_env: FACTORY_OPENROUTER_KEY
models:
  gptoss:
    provider: groq
    id: openai/gpt-oss-120b
    context: 131072
    max_tokens: 4096
  gptoss20:
    provider: groq
    id: openai/gpt-oss-20b
    context: 131072
  kimi:
    provider: groq
    id: moonshotai/kimi-k2-instruct
    context: 131072
  qwen:
    provider: openrouter
    id: qwen/qwen3-coder:free
    context: 262144
default:
  model: gptoss
  fallbacks: [gptoss20]
roles:
  builder:
    model: kimi
    engine: native
"""


class FakeClient:
    def __init__(self) -> None:
        self.ok, self.detail, self.pinged, self.listed = True, "responded: 'OK'", [], []
        self.ids: list[str] = ["b/model-2", "a/model-1"]
        self.error: str | None = None

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def ping(self, model: str):  # noqa: ANN201
        from factory.llm.client import PingResult

        self.pinged.append(model)
        return PingResult(model, self.ok, self.detail, 7)

    def list_models(self, provider: str) -> list[str]:
        self.listed.append(provider)
        if self.error:
            raise ModelListError(self.error)
        return self.ids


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
    secrets_file.write_text(f"# my keys\nFACTORY_GROQ_KEY={GROQ_KEY}\nexport FACTORY_OPENROUTER_KEY={OR_KEY}\n",
                            encoding="utf-8")
    os.chmod(secrets_file, 0o600)
    fake = FakeClient()
    ctx = context_for(cfg, home, port=PORT, secrets_path=secrets_file)
    ctx.cwd = tmp_path
    ctx.client_factory = lambda config: fake
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 50000))
    return ctx, client, cfg, secrets_file, fake


def _raw(cfg: Path) -> dict:
    return yaml.safe_load(cfg.read_text(encoding="utf-8"))


def _model(view: dict, name: str) -> dict:
    return next(m for p in view["providers"] for m in p["models"] if m["name"] == name)


# --- edit -------------------------------------------------------------------------------


def test_edit_provider_changes_url_and_models_keeps_key(env) -> None:
    _, client, cfg, secrets_file, _ = env
    before_secrets = secrets_file.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json={
        "preset": "groq", "name": "groq", "base_url": "https://proxy.example/groq/v1",
        "models": [{"original": "gptoss20", "id": "openai/gpt-oss-20b-new", "name": "gptoss20", "context": 65536},
                   {"id": "llama-3.3-70b-versatile", "name": "llama"}]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["models"] == ["gptoss20", "llama"] and body["test"] == ["gptoss20", "llama"]
    assert body["key_changed"] is False
    raw = _raw(cfg)
    assert raw["providers"]["groq"]["base_url"] == "https://proxy.example/groq/v1"
    assert raw["providers"]["groq"]["tokens_per_minute"] == 8000
    assert raw["models"]["gptoss20"] == {"provider": "groq", "id": "openai/gpt-oss-20b-new", "context": 65536}
    assert raw["models"]["gptoss"]["max_tokens"] == 4096  # untouched model kept as it was
    assert raw["models"]["llama"]["provider"] == "groq"
    assert secrets_file.read_text(encoding="utf-8") == before_secrets  # empty key field = keep
    assert Path(str(cfg) + ".bak").is_file()


def test_edit_provider_with_new_key_retests_all_its_models(env) -> None:
    _, client, _, secrets_file, _ = env
    resp = client.post("/api/models/provider", json={
        "preset": "groq", "base_url": "https://api.groq.com/openai/v1", "api_key": "gsk_rotatedKey5555zzzz", "models": []})
    assert resp.status_code == 200, resp.text
    assert resp.json()["test"] == ["gptoss", "gptoss20", "kimi"]
    assert "gsk_rotatedKey5555zzzz" not in resp.text
    assert "FACTORY_GROQ_KEY=gsk_rotatedKey5555zzzz" in secrets_file.read_text(encoding="utf-8")


def test_edit_model_rename_follows_every_reference(env) -> None:
    _, client, cfg, _, _ = env
    for old, new in (("gptoss", "oss120"), ("gptoss20", "oss20"), ("kimi", "k2")):
        resp = client.post("/api/models/model", json={"model": old, "id": f"x/{new}", "name": new, "context": 4096})
        assert resp.status_code == 200, resp.text
        assert resp.json()["renamed"] == {old: new} and resp.json()["test"] == [new]
    raw = _raw(cfg)
    assert raw["default"] == {"model": "oss120", "fallbacks": ["oss20"]}
    assert raw["roles"]["builder"] == {"model": "k2", "engine": "native"}
    assert set(raw["models"]) == {"oss120", "oss20", "k2", "qwen"}
    assert raw["models"]["oss120"]["max_tokens"] == 4096 and raw["models"]["oss120"]["id"] == "x/oss120"
    load_config(cfg, check_env=False)


def test_edit_model_empty_name_keeps_name(env) -> None:
    _, client, cfg, _, _ = env
    resp = client.post("/api/models/model", json={"model": "qwen", "id": "qwen/qwen3-coder", "name": "", "context": 1000})
    assert resp.status_code == 200 and resp.json()["model"] == "qwen"
    assert _raw(cfg)["models"]["qwen"]["id"] == "qwen/qwen3-coder"


@pytest.mark.parametrize("body, code, message", [
    ({"model": "missing", "id": "a/b"}, 404, "unknown model"),
    ({"model": "gptoss", "id": "a/b", "name": "qwen"}, 400, "already used"),
    ({"model": "gptoss", "id": "has space"}, 400, "no spaces"),
    ({"model": "gptoss", "id": "a/b", "name": "bad name!"}, 400, "letters, digits"),
])
def test_edit_model_errors_change_nothing(env, body: dict, code: int, message: str) -> None:
    _, client, cfg, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/model", json=body)
    assert resp.status_code == code and message in json.dumps(resp.json())
    assert cfg.read_text(encoding="utf-8") == before


def test_provider_form_cannot_edit_another_providers_model(env) -> None:
    _, client, cfg, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/provider", json={
        "preset": "groq", "base_url": "https://api.groq.com/openai/v1",
        "models": [{"original": "qwen", "id": "x/y"}]})
    assert resp.status_code == 400 and "belongs to provider 'openrouter'" in resp.text
    assert cfg.read_text(encoding="utf-8") == before


# --- delete -------------------------------------------------------------------------------


@pytest.mark.parametrize("model, use", [("gptoss", "the default model"), ("gptoss20", "a fallback"),
                                        ("kimi", "the builder role")])
def test_delete_model_refused_while_in_use(env, model: str, use: str) -> None:
    _, client, cfg, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    resp = client.post("/api/models/delete-model", json={"model": model})
    assert resp.status_code == 409
    text = resp.json()["detail"]["errors"][0]
    assert f"{model} is {use}" in text and "Model choices" in text
    assert cfg.read_text(encoding="utf-8") == before
    assert _model(client.get("/api/models").json(), model)["used_by"] == [use]


def test_delete_model_names_every_use(env) -> None:
    _, client, _, _, _ = env
    client.post("/api/models/assign", json={"default": "gptoss", "fallbacks": ["gptoss20"],
                                            "roles": {"builder": "gptoss", "planner": "gptoss"}})
    text = client.post("/api/models/delete-model", json={"model": "gptoss"}).json()["detail"]["errors"][0]
    assert "gptoss is the default model and the builder role and the planner role" in text


def test_delete_unused_model(env) -> None:
    _, client, cfg, _, _ = env
    before = cfg.read_text(encoding="utf-8")
    client.post("/api/models/assign", json={"default": "gptoss", "fallbacks": [], "roles": {"builder": None}})
    resp = client.post("/api/models/delete-model", json={"model": "kimi"})
    assert resp.status_code == 200 and resp.json()["deleted"] == ["kimi"]
    assert "kimi" not in _raw(cfg)["models"]
    assert "kimi" in Path(str(cfg) + ".bak").read_text(encoding="utf-8")
    assert before != cfg.read_text(encoding="utf-8")
    assert client.post("/api/models/delete-model", json={"model": "kimi"}).status_code == 404


def test_delete_provider_refused_lists_each_used_model(env) -> None:
    _, client, cfg, secrets_file, _ = env
    before, before_secrets = cfg.read_text(encoding="utf-8"), secrets_file.read_text(encoding="utf-8")
    resp = client.post("/api/models/delete-provider", json={"provider": "groq", "remove_key": True})
    assert resp.status_code == 409
    text = resp.json()["detail"]["errors"][0]
    assert "gptoss is the default model" in text and "gptoss20 is a fallback" in text
    assert "kimi is the builder role" in text
    assert cfg.read_text(encoding="utf-8") == before
    assert secrets_file.read_text(encoding="utf-8") == before_secrets


def test_delete_provider_with_key_removal(env) -> None:
    _, client, cfg, secrets_file, _ = env
    os.chmod(secrets_file, 0o644)
    resp = client.post("/api/models/delete-provider", json={"provider": "openrouter", "remove_key": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {"deleted_provider": "openrouter", "deleted": ["qwen"], "api_key_env": "FACTORY_OPENROUTER_KEY",
                    "key_removed": True, "note": ""}
    assert OR_KEY not in resp.text
    raw = _raw(cfg)
    assert "openrouter" not in raw["providers"] and "qwen" not in raw["models"]
    assert secrets_file.read_text(encoding="utf-8") == f"# my keys\nFACTORY_GROQ_KEY={GROQ_KEY}\n"
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600
    assert not secrets.is_set("FACTORY_OPENROUTER_KEY") and secrets.is_set("FACTORY_GROQ_KEY")
    load_config(cfg, check_env=True)


def test_delete_provider_keeping_key(env) -> None:
    _, client, cfg, secrets_file, _ = env
    before_secrets = secrets_file.read_text(encoding="utf-8")
    resp = client.post("/api/models/delete-provider", json={"provider": "openrouter", "remove_key": False})
    assert resp.status_code == 200 and resp.json()["key_removed"] is False
    assert "openrouter" not in _raw(cfg)["providers"]
    assert secrets_file.read_text(encoding="utf-8") == before_secrets


def test_delete_provider_keeps_a_key_another_provider_uses(env) -> None:
    _, client, cfg, secrets_file, _ = env
    raw = _raw(cfg)
    raw["providers"]["groq2"] = {"type": "openai", "base_url": "https://api.groq.com/openai/v1",
                                 "api_key_env": "FACTORY_OPENROUTER_KEY"}
    cfg.write_text(yaml.safe_dump(raw), encoding="utf-8")
    resp = client.post("/api/models/delete-provider", json={"provider": "openrouter", "remove_key": True})
    assert resp.status_code == 200 and resp.json()["key_removed"] is False
    assert "another provider uses it" in resp.json()["note"]
    assert OR_KEY in secrets_file.read_text(encoding="utf-8")


def test_delete_posts_follow_loopback_rules(env) -> None:
    _, client, cfg, secrets_file, _ = env
    before, before_secrets = cfg.read_text(encoding="utf-8"), secrets_file.read_text(encoding="utf-8")
    body = {"provider": "openrouter", "remove_key": True}
    assert client.post("/api/models/delete-provider", json=body,
                       headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/models/delete-provider", content=json.dumps(body),
                       headers={"Content-Type": "text/plain"}).status_code == 403
    assert client.post("/api/models/delete-model", json={"model": "qwen"},
                       headers={"Host": "evil.example"}).status_code == 403
    remote = TestClient(client.app, base_url=BASE, client=("10.0.0.5", 50000))
    assert remote.post("/api/models/delete-model", json={"model": "qwen"}).status_code == 403
    assert remote.post("/api/models/fetch", json={"provider": "groq"}).status_code == 403
    assert cfg.read_text(encoding="utf-8") == before
    assert secrets_file.read_text(encoding="utf-8") == before_secrets


# --- fetch -------------------------------------------------------------------------------


def test_fetch_models_with_fake_client(env) -> None:
    _, client, _, _, fake = env
    resp = client.post("/api/models/fetch", json={"provider": "groq"})
    assert resp.json() == {"provider": "groq", "ok": True, "ids": ["b/model-2", "a/model-1"], "error": ""}
    assert fake.listed == ["groq"]
    fake.error = f"HTTP 401 Invalid API Key {GROQ_KEY}"
    failed = client.post("/api/models/fetch", json={"provider": "groq"}).json()
    assert failed["ok"] is False and "HTTP 401 Invalid API Key" in failed["error"]
    assert GROQ_KEY not in json.dumps(failed) and "[REDACTED]" in failed["error"]
    assert client.post("/api/models/fetch", json={"provider": "nope"}).status_code == 404


def test_fetch_without_key_makes_no_request(env) -> None:
    _, client, _, secrets_file, fake = env
    secrets_file.write_text("", encoding="utf-8")
    resp = client.get("/api/models")  # reloads the secrets file
    assert resp.status_code == 200
    out = client.post("/api/models/fetch", json={"provider": "groq"}).json()
    assert out == {"provider": "groq", "ok": False, "ids": [], "error": "FACTORY_GROQ_KEY is not set"}
    assert fake.listed == []


def _list_client(tmp_path: Path, handler) -> LLMClient:  # noqa: ANN001
    return LLMClient(make_config(tmp_path), transport=httpx.MockTransport(handler))


def test_client_list_models_sends_key_only_in_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"object": "list", "data": [{"id": "z/one"}, {"id": "a/two"}, {"id": "a/two"},
                                                                    {"no": "id"}]})

    with _list_client(tmp_path, handler) as client:
        assert client.list_models("main") == ["a/two", "z/one"]
    assert str(seen[0].url) == "https://main.test/v1/models" and seen[0].method == "GET"
    assert seen[0].headers["authorization"] == f"Bearer {MAIN_KEY}"
    assert MAIN_KEY not in str(seen[0].url)


@pytest.mark.parametrize("response, message", [
    (httpx.Response(401, json={"error": {"message": "Invalid API Key"}}), "HTTP 401 Invalid API Key"),
    (httpx.Response(200, text="not json"), "not JSON"),
    (httpx.Response(200, json={"models": []}), "no model list"),
])
def test_client_list_models_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response, message: str) -> None:  # noqa: ANN001
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    with _list_client(tmp_path, lambda request: response) as client, pytest.raises(ModelListError) as exc:
        client.list_models("main")
    assert message in str(exc.value) and MAIN_KEY not in str(exc.value)


def test_client_list_models_connection_error_and_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    monkeypatch.delenv("TEST_MAIN_KEY", raising=False)
    with _list_client(tmp_path, boom) as client, pytest.raises(ModelListError, match="TEST_MAIN_KEY is not set"):
        client.list_models("main")
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    with _list_client(tmp_path, boom) as client, pytest.raises(ModelListError, match="connection error"):
        client.list_models("main")


# --- test on save -------------------------------------------------------------------------


def test_last_test_shown_and_forgotten_when_model_changes(env) -> None:
    _, client, _, _, fake = env
    fake.ok, fake.detail = False, "HTTP 404 model not found"
    client.post("/api/models/test", json={"model": "gptoss20"})
    client.post("/api/models/test", json={"model": "gptoss"})
    view = client.get("/api/models").json()
    assert _model(view, "gptoss20")["last_test"] == {"ok": False, "detail": "HTTP 404 model not found"}
    assert _model(view, "kimi")["last_test"] is None
    resp = client.post("/api/models/model", json={"model": "gptoss20", "id": "openai/gpt-oss-20b", "name": "oss20"})
    assert resp.json()["test"] == ["oss20"]
    view = client.get("/api/models").json()
    assert _model(view, "oss20")["last_test"] is None
    assert _model(view, "gptoss")["last_test"]["ok"] is False  # other models keep theirs
    # a failed model can still be chosen for a role or fallback (the page only warns)
    assert client.post("/api/models/assign", json={"default": "gptoss", "fallbacks": ["oss20"],
                                                   "roles": {"tester": "gptoss"}}).status_code == 200


# --- secrets.remove_key -----------------------------------------------------------------


def test_remove_key_keeps_other_lines(tmp_path: Path) -> None:
    path = tmp_path / "s.env"
    path.write_text("# FACTORY_A_KEY=commented\nFACTORY_A_KEY=aaaaaaaa\nexport FACTORY_B_KEY='bbbbbbbb'\n"
                    "FACTORY_A_KEY=dup-aaaaaa\n", encoding="utf-8")
    assert secrets.remove_key("FACTORY_A_KEY", path) is True
    assert path.read_text(encoding="utf-8") == "# FACTORY_A_KEY=commented\nexport FACTORY_B_KEY='bbbbbbbb'\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert secrets.remove_key("FACTORY_A_KEY", path) is False
    assert secrets.remove_key("FACTORY_X_KEY", tmp_path / "missing.env") is False
    with pytest.raises(secrets.SecretsFileError):
        secrets.remove_key("bad name\n", path)
