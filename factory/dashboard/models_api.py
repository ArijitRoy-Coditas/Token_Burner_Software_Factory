"""Models page backend (SPEC §15 Models): edit providers, models and role choices
in factory.yaml without editing it by hand.

- factory.yaml stores only the env var *name* of a key (``FACTORY_<NAME>_KEY``);
  the key itself goes to the secrets file via ``secrets.save_key`` (mode 600).
- Every save edits the parsed YAML (so settings the page does not show are kept),
  writes a candidate file next to factory.yaml, validates it with the normal
  ``load_config``, keeps the old file as ``factory.yaml.bak`` and then replaces
  factory.yaml atomically. An invalid candidate changes nothing.
- Responses never contain a key: only ``{set, hint}`` (last 4 characters).
- Edits (§23.10): a model row may carry ``original`` (its current name) to change
  its id, name or context; a rename also renames every reference (default,
  fallbacks, roles). Deletes are refused while a model is the default, a fallback
  or a role's model, naming each use. "Fetch models" asks the provider's
  ``GET /models`` through ``LLMClient.list_models`` (the only key reader).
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
from factory.config import ConfigError, FactoryConfig, load_config, missing_env_vars, model_references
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
    original: str | None = Field(default=None, max_length=64)  # set when editing an existing model


class ModelEditIn(BaseModel):
    model: str = Field(max_length=64)  # current name
    id: str = Field(max_length=200)
    name: str | None = Field(default=None, max_length=64)  # empty = keep the current name
    context: int = Field(default=DEFAULT_CONTEXT, ge=1, le=10_000_000)


class DeleteModelIn(BaseModel):
    model: str = Field(max_length=64)


class DeleteProviderIn(BaseModel):
    provider: str = Field(max_length=32)
    remove_key: bool = True


class FetchIn(BaseModel):
    provider: str = Field(max_length=32)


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
            "models": [{"name": m, "id": spec.get("id"), "context": spec.get("context"),
                        "used_by": model_usage(raw, m)}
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
    added, renamed = _merge_models(raw, name, body.models)
    default = raw.get("default") if isinstance(raw.get("default"), dict) else None
    if (default is None or not default.get("model")) and added:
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
    own = [m for m, spec in config.models.items() if spec.provider == name]
    return {"provider": name, "api_key_env": env, "models": added, "renamed": renamed,
            "key_changed": bool(key), "test": own if key else added,
            "missing_keys": missing_env_vars(config)}


def _merge_models(raw: dict[str, Any], provider: str, items: list[ModelIn]) -> tuple[list[str], dict[str, str]]:
    """Add new models and apply edits (``original`` set) for one provider.
    Returns (names saved, {old name: new name} for renames)."""
    models = _section(raw, "models")
    added: list[str] = []
    renamed: dict[str, str] = {}
    errors: list[str] = []
    for item in items:
        try:
            mname, old = _apply_model(raw, models, provider, item.original, item.id, item.name, item.context)
        except ModelsError as exc:
            errors += exc.errors
            continue
        added.append(mname)
        if old and old != mname:
            renamed[old] = mname
    if errors:
        raise ModelsError(errors)
    return added, renamed


def _apply_model(raw: dict[str, Any], models: dict[str, Any], provider: str, original: str | None,
                 model_id: str, name: str | None, context: int) -> tuple[str, str | None]:
    """Add one model, or edit ``original`` (id, context, and a rename that follows
    every reference). Returns (new name, original)."""
    model_id = model_id.strip()
    if not _MODEL_ID_RE.match(model_id):
        raise ModelsError([f"model id {model_id!r}: no spaces, 1-200 characters"])
    original = (original or "").strip() or None
    mname = (name or "").strip() or original or _default_model_name(model_id)
    if not _MODEL_NAME_RE.match(mname):
        raise ModelsError([f"model name {mname!r}: letters, digits, . _ - only"])
    if original is not None:
        spec = models.get(original)
        if not isinstance(spec, dict):
            raise ModelsError([f"unknown model {original!r}"], status=404)
        if spec.get("provider") != provider:
            raise ModelsError([f"model {original!r} belongs to provider {spec.get('provider')!r}"])
        if mname != original:
            if mname in models:
                raise ModelsError([f"model name {mname!r} is already used"])
            models[mname] = models.pop(original)
            _rename_references(raw, original, mname)
        models[mname].update({"id": model_id, "context": context})
        return mname, original
    current = models.get(mname) if isinstance(models.get(mname), dict) else None
    if current is not None and current.get("provider") != provider:
        raise ModelsError([f"model name {mname!r} is already used by provider {current.get('provider')!r}"])
    spec = current if current is not None else {}
    spec.update({"provider": provider, "id": model_id, "context": context})
    spec.setdefault("tool_mode", "native")
    models[mname] = spec
    return mname, None


def _rename_references(raw: dict[str, Any], old: str, new: str) -> None:
    default = raw.get("default")
    if isinstance(default, dict):
        if default.get("model") == old:
            default["model"] = new
        if isinstance(default.get("fallbacks"), list):
            default["fallbacks"] = [new if f == old else f for f in default["fallbacks"]]
    roles = raw.get("roles")
    if isinstance(roles, dict):
        for entry in roles.values():
            if isinstance(entry, dict) and entry.get("model") == old:
                entry["model"] = new


def model_usage(raw: dict[str, Any], model: str) -> list[str]:
    """Where ``model`` is used, as page text: "the default model", "a fallback",
    "the builder role" (empty = free to delete)."""
    uses: list[str] = []
    for loc, name in model_references(raw):
        if name != model:
            continue
        if loc == "default.model":
            uses.append("the default model")
        elif loc.startswith("default.fallbacks"):
            uses.append("a fallback")
        else:
            uses.append(f"the {loc.split('.')[1]} role")
    return list(dict.fromkeys(uses))


def edit_model(config_path: Path, body: ModelEditIn) -> dict[str, Any]:
    """Change one model's id, name or context (a rename follows its references)."""
    raw = read_raw(config_path)
    models = _section(raw, "models")
    spec = models.get(body.model)
    if not isinstance(spec, dict):
        raise ModelsError([f"unknown model {body.model!r}"], status=404)
    mname, _ = _apply_model(raw, models, str(spec.get("provider")), body.model, body.id, body.name, body.context)
    config = save_config(config_path, raw)
    return {"model": mname, "renamed": {body.model: mname} if mname != body.model else {},
            "test": [mname], "missing_keys": missing_env_vars(config)}


def _in_use_error(uses: dict[str, list[str]], what: str) -> ModelsError:
    lines = [f"{m} is {' and '.join(u)}" for m, u in uses.items()]
    return ModelsError([f"cannot delete {what}: " + "; ".join(lines)
                        + ". Change these under Model choices first."], status=409)


def delete_model(config_path: Path, body: DeleteModelIn) -> dict[str, Any]:
    """Remove one model; refused (409, naming each use) while anything uses it."""
    raw = read_raw(config_path)
    models = _section(raw, "models")
    if body.model not in models:
        raise ModelsError([f"unknown model {body.model!r}"], status=404)
    uses = model_usage(raw, body.model)
    if uses:
        raise _in_use_error({body.model: uses}, f"model {body.model}")
    del models[body.model]
    save_config(config_path, raw)
    return {"deleted": [body.model]}


def delete_provider(config_path: Path, body: DeleteProviderIn, secrets_path: Path | None) -> dict[str, Any]:
    """Remove a provider and all its models; refused while any of them is used.
    With ``remove_key``, also remove its key line from the secrets file (unless
    another provider names the same env var)."""
    raw = read_raw(config_path)
    providers, models = _section(raw, "providers"), _section(raw, "models")
    provider = providers.get(body.provider)
    if provider is None:
        raise ModelsError([f"unknown provider {body.provider!r}"], status=404)
    own = [m for m, spec in models.items() if isinstance(spec, dict) and spec.get("provider") == body.provider]
    uses = {m: u for m in own if (u := model_usage(raw, m))}
    if uses:
        raise _in_use_error(uses, f"provider {body.provider}")
    for m in own:
        del models[m]
    del providers[body.provider]
    env = provider.get("api_key_env") if isinstance(provider, dict) else None
    shared = any(isinstance(p, dict) and p.get("api_key_env") == env for p in providers.values())
    removed = {"done": False}

    def drop_key() -> None:
        if body.remove_key and env and not shared:
            try:
                removed["done"] = secrets.remove_key(env, secrets_path)
            except secrets.SecretsFileError as exc:
                raise ModelsError([str(exc)]) from exc

    save_config(config_path, raw, before_replace=drop_key)
    note = ""
    if body.remove_key and env and shared:
        note = f"{env} kept: another provider uses it"
    elif removed["done"] and secrets.is_set(env):
        note = f"{env} removed from the secrets file but still set in the dashboard's environment"
    return {"deleted_provider": body.provider, "deleted": own, "api_key_env": env,
            "key_removed": removed["done"], "note": note}


# --- fetch models ------------------------------------------------------------------


def fetch_models(config_path: Path, provider: str, client_factory: Callable[[FactoryConfig], Any]) -> dict[str, Any]:
    """The provider's own model list (``GET <base_url>/models`` with the saved key).
    Errors come back as text (redacted), never with the key."""
    from factory.llm.client import ModelListError

    try:
        config = load_config(Path(config_path), check_env=False)
    except ConfigError as exc:
        raise ModelsError(exc.errors) from exc
    if provider not in config.providers:
        raise ModelsError([f"unknown provider {provider!r}"], status=404)
    env = config.providers[provider].api_key_env
    if config.providers[provider].type == "openai" and env and not secrets.is_set(env):
        return {"provider": provider, "ok": False, "ids": [], "error": f"{env} is not set"}
    try:
        with client_factory(config) as client:
            ids = list(client.list_models(provider))
    except ModelListError as exc:
        return {"provider": provider, "ok": False, "ids": [], "error": secrets.redact(str(exc))}
    return {"provider": provider, "ok": True, "ids": ids, "error": ""}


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
