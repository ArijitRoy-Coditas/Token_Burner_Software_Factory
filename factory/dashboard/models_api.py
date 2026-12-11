"""Models page backend (SPEC §15 Models): edit providers, models and role choices
in factory.yaml without editing it by hand.

- factory.yaml stores only the env var *name* of a key (``FACTORY_<NAME>_KEY``);
  the key itself goes to the secrets file via ``secrets.save_key`` (mode 600).
- Every save edits the parsed YAML (so settings the page does not show are kept),
  writes a candidate file next to factory.yaml, validates it with the normal
  ``load_config``, keeps the old file as ``factory.yaml.bak`` and then replaces
  factory.yaml atomically. An invalid candidate changes nothing.
- Responses never contain a key: only ``{set, hint}`` (last 4 characters).
"""

import os
import re
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from factory import secrets
from factory.config import ConfigError, FactoryConfig, load_config, missing_env_vars
from factory.models import ROLES

PRESETS: dict[str, dict[str, str]] = {
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1"},
    "groq": {"label": "Groq", "base_url": "https://api.groq.com/openai/v1"},
    "nvidia": {"label": "NVIDIA NIM", "base_url": "https://integrate.api.nvidia.com/v1"},
    "xai": {"label": "xAI", "base_url": "https://api.x.ai/v1"},
    "custom": {"label": "Custom", "base_url": ""},
}
DEFAULT_CONTEXT = 32768
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MODEL_ID_RE = re.compile(r"^[^\s]{1,200}$")
_URL_RE = re.compile(r"^(https://[^\s/]+|http://(127\.0\.0\.1|localhost)(:\d+)?)(/[^\s]*)?$")


class ModelsError(Exception):
    """A Models request that cannot be applied; ``errors`` are shown on the page."""

    def __init__(self, errors: list[str], status: int = 400):
        super().__init__("; ".join(errors))
        self.errors = errors
        self.status = status


class ModelIn(BaseModel):
    id: str = Field(max_length=200)
    name: str | None = Field(default=None, max_length=64)
    context: int = Field(default=DEFAULT_CONTEXT, ge=1, le=10_000_000)


class ProviderIn(BaseModel):
    preset: str = "custom"
    name: str | None = Field(default=None, max_length=32)
    base_url: str = Field(max_length=500)
    api_key: str | None = Field(default=None, max_length=512)  # never echoed, never in factory.yaml
    models: list[ModelIn] = Field(default_factory=list, max_length=50)


class AssignIn(BaseModel):
    default: str = Field(max_length=64)
    fallbacks: list[str] | None = None
    roles: dict[str, str | None] = {}


# --- reading ------------------------------------------------------------------


def read_raw(config_path: Path) -> dict[str, Any]:
    path = Path(config_path)
    if not path.is_file():
        return {"team": "factory", "home": "./.factory", "providers": {}, "models": {}}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ModelsError([f"{path}: top level must be a mapping"])
    return raw


def _section(raw: dict[str, Any], key: str) -> dict[str, Any]:
    value = raw.get(key)
    if not isinstance(value, dict):
        value = {}
        raw[key] = value
    return value


def env_name_for(provider: str) -> str:
    return f"FACTORY_{re.sub(r'[^A-Z0-9]', '_', provider.upper())}_KEY"


def view(config_path: Path) -> dict[str, Any]:
    """Everything the Models page shows. Keys appear only as ``{set, hint}``."""
    raw = read_raw(config_path)
    providers, models = _section(raw, "providers"), _section(raw, "models")
    default = raw.get("default") if isinstance(raw.get("default"), dict) else {}
    roles_raw = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    out_providers = []
    for name, p in providers.items():
        p = p if isinstance(p, dict) else {}
        env = p.get("api_key_env")
        out_providers.append({
            "name": name, "type": p.get("type", "openai"), "base_url": p.get("base_url"),
            "api_key_env": env, "key": secrets.key_hint(env) if env else {"set": False, "hint": ""},
            "models": [{"name": m, "id": spec.get("id"), "context": spec.get("context")}
                       for m, spec in models.items() if isinstance(spec, dict) and spec.get("provider") == name],
        })
    try:
        load_config(Path(config_path), check_env=False)
        errors: list[str] = []
    except ConfigError as exc:
        errors = exc.errors
    return {
        "config_path": str(config_path), "providers": out_providers,
        "default": default.get("model"), "fallbacks": list(default.get("fallbacks") or []),
        "roles": {r: (roles_raw.get(r) or {}).get("model") if isinstance(roles_raw.get(r), dict) else None
                  for r in ROLES},
        "role_names": list(ROLES), "presets": PRESETS, "errors": errors,
    }


# --- writing ------------------------------------------------------------------


def save_config(config_path: Path, raw: dict[str, Any],
                before_replace: Callable[[], None] | None = None) -> FactoryConfig:
    """Validate ``raw`` with ``load_config`` as a candidate file, keep a ``.bak``,
    then atomically replace factory.yaml. ``before_replace`` runs after validation
    (used to store a key only when the config is good)."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=False)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            config = load_config(tmp, check_env=False)
        except ConfigError as exc:
            raise ModelsError(exc.errors) from exc
        if before_replace is not None:
            before_replace()
        if path.is_file():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return config


def _default_model_name(model_id: str) -> str:
    tail = model_id.rstrip("/").split("/")[-1].split(":")[0]
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", tail).strip("-.") or "model"
    return name[:64]


def add_provider(config_path: Path, body: ProviderIn, secrets_path: Path | None) -> dict[str, Any]:
    """Add or update one OpenAI-compatible provider and its models; store its key."""
    errors: list[str] = []
    if body.preset not in PRESETS:
        errors.append(f"unknown preset {body.preset!r}")
    name = (body.name or (body.preset if body.preset != "custom" else "")).strip().lower()
    if not _PROVIDER_RE.match(name):
        errors.append("provider name: lowercase letters, digits, - or _ (start with a letter)")
    base_url = body.base_url.strip().rstrip("/")
    if not _URL_RE.match(base_url):
        errors.append("base URL must be https://… (http:// only for localhost)")
    if errors:
        raise ModelsError(errors)

    raw = read_raw(config_path)
    providers, models = _section(raw, "providers"), _section(raw, "models")
    existing = providers.get(name) if isinstance(providers.get(name), dict) else None
    if existing is not None and existing.get("type", "openai") != "openai":
        raise ModelsError([f"provider {name!r} is not an OpenAI-compatible provider"])
    env = (existing or {}).get("api_key_env") or env_name_for(name)
    key = (body.api_key or "").strip()
    if not key and not secrets.is_set(env):
        raise ModelsError([f"an API key is required for {name} ({env} is not set)"])
    if existing is None and not body.models:
        raise ModelsError(["add at least one model"])

    provider = existing if existing is not None else {"type": "openai"}
    provider["base_url"] = base_url
    provider["api_key_env"] = env
    providers[name] = provider
    added = _merge_models(models, name, body.models)
    default = raw.get("default") if isinstance(raw.get("default"), dict) else None
    if default is None or not default.get("model"):
        raw["default"] = {**(default or {}), "model": added[0]}

    def store_key() -> None:
        if key:
            try:
                secrets.save_key(env, key, secrets_path)
            except secrets.SecretsFileError as exc:
                raise ModelsError([str(exc)]) from exc

    if key and not secrets.valid_key_value(key):  # before anything is written
        raise ModelsError([secrets.KEY_SHAPE_MESSAGE])
    config = save_config(config_path, raw, before_replace=store_key)
    return {"provider": name, "api_key_env": env, "models": added, "missing_keys": missing_env_vars(config)}


def _merge_models(models: dict[str, Any], provider: str, items: list[ModelIn]) -> list[str]:
    added: list[str] = []
    errors: list[str] = []
    for item in items:
        model_id = item.id.strip()
        if not _MODEL_ID_RE.match(model_id):
            errors.append(f"model id {item.id!r}: no spaces, 1-200 characters")
            continue
        mname = (item.name or "").strip() or _default_model_name(model_id)
        if not _MODEL_NAME_RE.match(mname):
            errors.append(f"model name {mname!r}: letters, digits, . _ - only")
            continue
        current = models.get(mname) if isinstance(models.get(mname), dict) else None
        if current is not None and current.get("provider") != provider:
            errors.append(f"model name {mname!r} is already used by provider {current.get('provider')!r}")
            continue
        spec = current if current is not None else {}
        spec.update({"provider": provider, "id": model_id, "context": item.context})
        spec.setdefault("tool_mode", "native")
        models[mname] = spec
        added.append(mname)
    if errors:
        raise ModelsError(errors)
    return added


def assign(config_path: Path, body: AssignIn) -> dict[str, Any]:
    """Set the default model (and fallbacks) and the per-role models (None = default)."""
    raw = read_raw(config_path)
    unknown_roles = [r for r in body.roles if r not in ROLES]
    if unknown_roles:
        raise ModelsError([f"unknown role {r!r}" for r in unknown_roles])
    default = raw.get("default") if isinstance(raw.get("default"), dict) else {}
    default["model"] = body.default
    if body.fallbacks is not None:
        default["fallbacks"] = [f for f in body.fallbacks if f and f != body.default]
    raw["default"] = default
    roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    for role, model in body.roles.items():
        entry = roles.get(role) if isinstance(roles.get(role), dict) else {}
        if model:
            entry["model"] = model
        else:
            entry.pop("model", None)
        if entry:
            roles[role] = entry
        else:
            roles.pop(role, None)
    if roles:
        raw["roles"] = roles
    else:
        raw.pop("roles", None)
    config = save_config(config_path, raw)
    return {"default": body.default, "missing_keys": missing_env_vars(config)}


# --- test ping ------------------------------------------------------------------


def test_model(config_path: Path, model: str, client_factory: Callable[[FactoryConfig], Any]) -> dict[str, Any]:
    """The ``factory doctor`` ping (``LLMClient.ping``) for one model."""
    try:
        config = load_config(Path(config_path), check_env=False)
    except ConfigError as exc:
        raise ModelsError(exc.errors) from exc
    if model not in config.models:
        raise ModelsError([f"unknown model {model!r}"], status=404)
    provider = config.providers[config.models[model].provider]
    if provider.type != "fake" and provider.api_key_env and not secrets.is_set(provider.api_key_env):
        return {"model": model, "ok": False, "detail": f"{provider.api_key_env} is not set", "duration_ms": 0}
    with client_factory(config) as client:
        result = client.ping(model)
    return {"model": model, "ok": bool(result.ok), "detail": secrets.redact(str(result.detail)),
            "duration_ms": int(result.duration_ms)}
