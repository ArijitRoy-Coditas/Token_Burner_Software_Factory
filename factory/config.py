"""Load and validate factory.yaml (SPEC §7).

Validation collects ALL problems (AC-1.1) and checks env vars only through
``secrets.is_set``: this module never reads a secret value.
"""

import re
from pathlib import Path
from urllib.parse import urlsplit
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from factory import secrets
from factory.models import ROLES, Role

Positive = Annotated[int, Field(ge=1)]
NonNegative = Annotated[int, Field(ge=0)]
ScenarioName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProviderConfig(_Section):
    type: Literal["openai", "fake"] = "openai"
    base_url: str | None = None
    api_key_env: str | None = None
    requests_per_minute: Positive = 30
    max_concurrent: Positive = 1
    tokens_per_minute: Positive | None = None  # optional; prompt + max_tokens must fit in the last 60 s (§9.1)
    scenario: ScenarioName | None = None  # type fake only: tests/fixtures/fake/<scenario>/ (§9.4)

    @model_validator(mode="after")
    def _openai_needs_endpoint(self) -> "ProviderConfig":
        if self.type == "openai":
            missing = [f for f in ("base_url", "api_key_env") if not getattr(self, f)]
            if missing:
                raise ValueError(f"type 'openai' requires {' and '.join(missing)}")
            if self.scenario is not None:
                raise ValueError("scenario is only valid for type 'fake'")
        return self


class ModelConfig(_Section):
    provider: str
    id: str
    context: Positive
    max_tokens: Positive | None = None
    tool_mode: Literal["native", "json"] = "native"
    price_in: Annotated[float, Field(ge=0)] = 0.0  # USD per million tokens
    price_out: Annotated[float, Field(ge=0)] = 0.0
    # Opt-in, NVIDIA NIM only: sends chat_template_kwargs.enable_thinking=<value>.
    # Unset (the default) sends nothing. Valid only for a model whose provider is
    # the official endpoint (see is_official_nvidia_nim).
    nvidia_enable_thinking: bool | None = None
    structured_finish_schema: bool = False  # inline local refs and retain fields required at finish


NVIDIA_NIM_HOST = "integrate.api.nvidia.com"


def is_official_nvidia_nim(base_url: str | None) -> bool:
    """True only for https://integrate.api.nvidia.com/... (no other host, port or scheme)."""
    if not base_url:
        return False
    parts = urlsplit(base_url)
    return (parts.scheme == "https" and parts.hostname == NVIDIA_NIM_HOST
            and parts.port is None and not parts.username and not parts.password)


EngineName = Literal["native", "opencode"]


class DefaultConfig(_Section):
    model: str
    fallbacks: list[str] = []
    engine: EngineName = "native"


class RoleConfig(_Section):
    model: str | None = None
    engine: EngineName | None = None


class AnalystRoleConfig(RoleConfig):
    indexed_sources: bool = False


class TesterRoleConfig(RoleConfig):
    # Opt-in compact protocol (§23.26): no tools, one structured finish with the
    # test sources, validated and written by the factory. Default: the tool protocol.
    compact: bool = False
    # Some providers reliably emit just one independent test per finish.
    compact_batch_size: int = Field(default=4, ge=1, le=4)


class PlannerRoleConfig(RoleConfig):
    normalize_test_checks: bool = False


class ReviewerRoleConfig(RoleConfig):
    inline_small_diff: bool = False


class QAConfig(_Section):
    """Post-build QA agent (§11.8, §23.30): exercises the running app per acceptance
    criterion with recorded evidence. Off by default."""

    enabled: bool = False
    model: str | None = None  # default: default.model
    max_steps: Positive = 40
    start_timeout_seconds: Positive = 30
    request_timeout_seconds: Positive = 10
    # What the Tester's up-front hidden tests do when QA is on: "gate" (they still
    # decide, as without QA), "advisory" (run and reported, never fail the run),
    # "off" (the Tester is not run).
    hidden_tests: Literal["gate", "advisory", "off"] = "advisory"
    @field_validator("hidden_tests", mode="before")
    @classmethod
    def _yaml_off(cls, value: object) -> object:
        """YAML 1.1 reads a bare ``off`` as ``false``; take it as "off"."""
        return "off" if value is False else value

    # Bug lifecycle (§11.9): a bug reopened more often than this is closed as
    # "won't fix in this run" and never triaged again.
    max_reopens: NonNegative = 2


class RolesConfig(_Section):
    mapper: RoleConfig | None = None
    analyst: AnalystRoleConfig | None = None
    tester: TesterRoleConfig | None = None
    planner: PlannerRoleConfig | None = None
    builder: RoleConfig | None = None
    reviewer: ReviewerRoleConfig | None = None
    fixer: RoleConfig | None = None


class LimitsConfig(_Section):
    max_parallel_agents: Positive = 1
    run_max_minutes: Positive = 120
    run_max_tokens: Positive = 2_000_000
    builder_max_steps: Positive = 40
    agent_max_steps: Positive = 15
    task_max_builder_runs: Positive = 5
    review_max_rounds: NonNegative = 2
    # After the last review round with the gate passed (AC-7.3): approve with the open
    # issues logged, or fail the task. A missing or unreadable review always fails.
    review_exhausted: Literal["approve_with_notes", "fail"] = "approve_with_notes"
    final_gate_max_cycles: NonNegative = 3
    ci_fix_max_cycles: NonNegative = 2
    max_questions: NonNegative = 3
    question_timeout_minutes: Positive = 10
    tool_output_max_lines: Positive = 200
    read_file_max_lines: Positive = 400
    agent_max_calls_per_step: Positive = 8
    mapper_max_files_read: Positive = 25
    command_timeout_seconds: Positive = 600


class StatusConfig(_Section):
    every_seconds: Positive = 180
    post_to_github_issue: bool = False


class UiChecksConfig(_Section):
    enabled: bool = True
    start_timeout_seconds: Positive = 120


class GitHubConfig(_Section):
    """GitHub (§13, §23.46). ``--repo`` may also be a GitHub URL or ``owner/repo``,
    with or without ``enabled``. The token: ``run_token_env`` / ``setup_token_env``
    when set, else ``GH_TOKEN`` / ``GITHUB_TOKEN``, else the GitHub CLI's login
    (``gh auth login``); ``factory doctor`` reports which one it found."""

    enabled: bool = False
    upstream: str | None = None  # used when `factory run` / `setup-repo` get no repo
    fork: bool = True  # fork first (never for a repo you own); false: push to upstream itself
    setup_token_env: str | None = None
    run_token_env: str | None = None
    pr_base: str | None = None  # null: the upstream repo's default branch
    pr_target: Literal["fork", "upstream", "none"] = "fork"  # where the pull request is opened
    # Push the work to this branch of push_repo after every merged task and at the end,
    # e.g. "main" when the last commit on main is what counts (§23.49). Fast-forward
    # only; the factory's trail (factory-logs/, FACTORY.md) rides on top of it.
    push_branch: str | None = None
    auto_merge: bool = False
    commit_artifacts: bool = False
    wait_for_ci_minutes: Positive = 20
    ticket_from_issue: int | None = None

    @model_validator(mode="after")
    def _enabled_needs_fields(self) -> "GitHubConfig":
        if self.enabled and not self.upstream:
            raise ValueError("enabled github requires upstream (owner/repo or its URL)")
        return self


class FloorConfig(_Section):
    """Factory Floor, the organisers' live screen (§23.49): pipeline at start, a heartbeat
    every minute, done at the end. Off until url is set; the token is a secret."""

    url: str | None = None  # e.g. https://factory-floor.example/v1/events
    token_env: str | None = "FACTORY_FLOOR_TOKEN"
    every_seconds: Positive = 60  # heartbeat when nothing changed (the screen marks 3 minutes of silence STALLED)
    poll_seconds: Positive = 5  # how often the run files are checked for a change
    timeout_seconds: Positive = 5  # per request ("use a short timeout, about 5 seconds")
    max_per_minute: Positive = 25  # the server allows 30 a minute
    final_wait_seconds: Positive = 30  # at the end, keep retrying `done` this long


class ProjectConfig(_Section):
    """What the operator knows about the project before the run (§23.50): the stack,
    conventions, where agent rules live. Shown to every agent that plans or writes code."""

    notes: str = ""


class CacheConfig(_Section):
    enabled: bool = False


_ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
EnvName = Annotated[str, Field(pattern=_ENV_NAME)]
# The factory sets these itself (§10.3); a project setting must not replace them.
RESERVED_ENV = {"PATH", "HOME", "LANG", "LC_ALL", "TERM", "CI", "PYTHONDONTWRITEBYTECODE", "PYTHONPATH",
                "VIRTUAL_ENV", "GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT", "NODE_OPTIONS"}
_SECRET_LOOKING = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIALS?)$", re.IGNORECASE)


class SandboxConfig(_Section):
    mode: Literal["local", "docker"] = "local"
    docker_image: str | None = None
    # What the project's tests and app need from the environment (§10.3, §23.47), e.g. a
    # Postgres test database. pass_env: names whose values come from the secrets file or
    # the terminal (DATABASE_URL, PGPASSWORD …); env: plain, non-secret values (NODE_ENV).
    pass_env: list[EnvName] = []
    env: dict[EnvName, str] = {}
    # A private npm registry (scoped packages): this .npmrc is copied into the factory's
    # own HOME so installs can authenticate (§23.50). The file stays out of every repo.
    npmrc: str | None = None

    @model_validator(mode="after")
    def _docker_needs_image(self) -> "SandboxConfig":
        if self.mode == "docker" and not self.docker_image:
            raise ValueError("mode 'docker' requires docker_image")
        return self

    @model_validator(mode="after")
    def _project_env(self) -> "SandboxConfig":
        reserved = sorted((set(self.pass_env) | set(self.env)) & RESERVED_ENV)
        if reserved:
            raise ValueError(f"the factory sets {', '.join(reserved)} itself; remove it from pass_env/env")
        secret = sorted(n for n in self.env if _SECRET_LOOKING.search(n))
        if secret:
            raise ValueError(f"{', '.join(secret)} looks secret: put its value in ~/.config/factory/secrets.env "
                             "and list the name under sandbox.pass_env instead of sandbox.env")
        return self


class FactoryConfig(_Section):
    team: Annotated[str, Field(min_length=1)]
    home: Path = Path("./.factory")
    providers: Annotated[dict[str, ProviderConfig], Field(min_length=1)]
    models: Annotated[dict[str, ModelConfig], Field(min_length=1)]
    default: DefaultConfig
    roles: RolesConfig = Field(default_factory=RolesConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    status: StatusConfig = Field(default_factory=StatusConfig)
    ui_checks: UiChecksConfig = Field(default_factory=UiChecksConfig)
    qa: QAConfig = Field(default_factory=QAConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    floor: FloorConfig = Field(default_factory=FloorConfig)
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    def _role(self, role: Role) -> RoleConfig | None:
        return getattr(self.roles, role)

    def model_for_role(self, role: Role) -> str:
        override = self._role(role)
        return override.model if override and override.model else self.default.model

    def tester_compact(self) -> bool:
        """The opt-in compact Tester protocol (§23.26); off unless ``roles.tester.compact``."""
        return bool(self.roles.tester and self.roles.tester.compact)

    def engine_for_role(self, role: Role) -> EngineName:
        override = self._role(role)
        return override.engine if override and override.engine else self.default.engine

    def used_models(self) -> list[str]:
        """Models referenced by default (model + fallbacks) or any role, in order."""
        names = [self.default.model, *self.default.fallbacks]
        names += [self.model_for_role(role) for role in ROLES]  # type: ignore[arg-type]
        if self.qa.enabled:
            names.append(self.qa_model())
        return list(dict.fromkeys(names))

    def qa_model(self) -> str:
        return self.qa.model or self.default.model

    def hidden_tests_mode(self) -> str:
        """How the Tester's hidden tests count: "gate" unless QA is on (§23.30)."""
        return self.qa.hidden_tests if self.qa.enabled else "gate"

    def uses_engine(self, engine: EngineName) -> bool:
        return any(self.engine_for_role(role) == engine for role in ROLES)  # type: ignore[arg-type]

    def home_path(self, cwd: Path | None = None) -> Path:
        """factory_home, resolved relative to the working directory."""
        return ((cwd or Path.cwd()) / self.home).resolve()

    def required_env_vars(self) -> list[str]:
        """Secret env var names a run with this config needs (non-fake providers of
        used models). Names only, never values. A GitHub token is not required here:
        a `gh auth login` is enough, and doctor reports which token it found."""
        names: list[str] = []
        for model in self.used_models():
            provider = self.providers[self.models[model].provider]
            if provider.type != "fake" and provider.api_key_env and provider.api_key_env not in names:
                names.append(provider.api_key_env)
        return names

    def env_var_names(self) -> list[str]:
        """Every configured ``*_env`` name (for redaction)."""
        names = [p.api_key_env for p in self.providers.values() if p.api_key_env]
        names += [n for n in (self.github.setup_token_env, self.github.run_token_env, self.floor.token_env) if n]
        return names

    @model_validator(mode="after")
    def _no_factory_keys_in_the_sandbox(self) -> "FactoryConfig":
        """Model and GitHub keys never reach a project's tests or app (§10.3)."""
        leaked = sorted(set(self.sandbox.pass_env) & set(self.env_var_names()))
        if leaked:
            raise ValueError(f"sandbox.pass_env: {', '.join(leaked)} is a factory key and is never passed "
                             "to the project's tests or app")
        return self

    @model_validator(mode="after")
    def _nvidia_thinking_only_on_nim(self) -> "FactoryConfig":
        for name, model in self.models.items():
            if model.nvidia_enable_thinking is None:
                continue
            provider = self.providers.get(model.provider)
            if provider is None or provider.type != "openai" or not is_official_nvidia_nim(provider.base_url):
                raise ValueError(
                    f"models.{name}.nvidia_enable_thinking is only valid for a provider whose base_url is "
                    f"the official NVIDIA NIM endpoint https://{NVIDIA_NIM_HOST}/v1"
                )
        return self


class ConfigError(Exception):
    """factory.yaml is missing or invalid. ``errors`` lists every problem found."""

    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


def load_config(path: Path, *, require_setup_token: bool = False, check_env: bool = True) -> FactoryConfig:
    """Read, validate and return the config. Raises ConfigError with all problems.
    ``check_env=False`` skips the secret env var checks (the dashboard can show runs
    without keys; it checks them with ``missing_env_vars`` before starting a run)."""
    raw = _read_yaml(Path(path))
    config, errors = validate_config(raw, require_setup_token=require_setup_token, check_env=check_env)
    if config is None:
        raise ConfigError(errors)
    secrets.register_names(config.env_var_names())
    return config


def missing_env_vars(config: FactoryConfig) -> list[str]:
    """Required env var names that are not set in this process (``secrets.is_set``)."""
    return [name for name in config.required_env_vars() if not secrets.is_set(name)]


def validate_config(
    raw: Any, *, require_setup_token: bool = False, check_env: bool = True
) -> tuple[FactoryConfig | None, list[str]]:
    """Return (config, []) if valid, else (None, every error found)."""
    if not isinstance(raw, dict):
        return None, ["factory.yaml: top level must be a mapping"]
    errors: list[str] = []
    config: FactoryConfig | None = None
    try:
        config = FactoryConfig.model_validate(raw)
    except ValidationError as exc:
        errors += [_format_error(e) for e in exc.errors()]
    errors += _check_references(raw)
    if check_env:
        errors += _check_env(raw, require_setup_token)
    return (config if not errors else None), errors


def _read_yaml(path: Path) -> Any:
    if not path.is_file():
        raise ConfigError([f"{path}: file not found (copy factory.yaml.example)"])
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError([f"{path}: invalid YAML: {exc}"]) from exc


def _format_error(error: Any) -> str:
    loc = ".".join(str(part) for part in error["loc"]) or "factory.yaml"
    msg = str(error["msg"]).removeprefix("Value error, ")
    return f"{loc}: {msg}"


def _mapping(raw: Any, key: str) -> dict[str, Any]:
    value = raw.get(key) if isinstance(raw, dict) else None
    return value if isinstance(value, dict) else {}


def _used_models(raw: dict[str, Any]) -> list[tuple[str, Any]]:
    """(location, model name) for every model reference in default and roles."""
    default = _mapping(raw, "default")
    refs: list[tuple[str, Any]] = []
    if "model" in default:
        refs.append(("default.model", default["model"]))
    fallbacks = default.get("fallbacks")
    if isinstance(fallbacks, list):
        refs += [(f"default.fallbacks.{i}", name) for i, name in enumerate(fallbacks)]
    for role, settings in _mapping(raw, "roles").items():
        if isinstance(settings, dict) and settings.get("model") is not None:
            refs.append((f"roles.{role}.model", settings["model"]))
    qa = _mapping(raw, "qa")
    if qa.get("model") is not None:
        refs.append(("qa.model", qa["model"]))
    return refs


def model_references(raw: dict[str, Any]) -> list[tuple[str, Any]]:
    """Public view of ``_used_models`` (the Models page refuses deletes of used models)."""
    return _used_models(raw)


def _check_references(raw: dict[str, Any]) -> list[str]:
    providers = _mapping(raw, "providers")
    models = _mapping(raw, "models")
    errors: list[str] = []
    for name, model in models.items():
        provider = model.get("provider") if isinstance(model, dict) else None
        if isinstance(provider, str) and provider not in providers:
            errors.append(f"models.{name}.provider: unknown provider '{provider}'")
    for loc, name in _used_models(raw):
        if isinstance(name, str) and name not in models:
            errors.append(f"{loc}: unknown model '{name}'")
    return errors


def _missing_env(loc: str, name: Any) -> list[str]:
    if isinstance(name, str) and name and not secrets.is_set(name):
        return [f"{loc}: environment variable {name} is not set"]
    return []


def _check_env(raw: dict[str, Any], require_setup_token: bool) -> list[str]:
    """Every ``*_env`` of an enabled feature must be set (checked with is_set only)."""
    providers = _mapping(raw, "providers")
    models = _mapping(raw, "models")
    used_providers: dict[str, None] = {}
    for _, name in _used_models(raw):
        model = models.get(name) if isinstance(name, str) else None
        if isinstance(model, dict) and isinstance(model.get("provider"), str):
            used_providers[model["provider"]] = None
    errors: list[str] = []
    for name in used_providers:
        provider = providers.get(name)
        if isinstance(provider, dict) and provider.get("type", "openai") != "fake":
            errors += _missing_env(f"providers.{name}.api_key_env", provider.get("api_key_env"))
    github = _mapping(raw, "github")
    if require_setup_token:
        name = github.get("setup_token_env")
        if not name:
            errors.append("github.setup_token_env: required to fork the repo")
        errors += _missing_env("github.setup_token_env", name)
    return errors
