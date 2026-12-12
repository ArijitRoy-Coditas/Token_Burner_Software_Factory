"""Preflight checks behind `factory doctor` (FR-1, SPEC §5.1 station 0, §19).

- AC-1.2: one tiny request to every model used by ``default`` or ``roles``.
- AC-1.3: required binaries (git, rg; opencode/docker when configured) and
  optional ones (gitleaks, opencode, Playwright browsers).
- AC-1.4: GitHub token check; the GitHub adapter comes in M10, so an enabled
  GitHub config fails here until then instead of passing unchecked.
- AC-1.5 (``--repo``): detect runner, install and build by heuristics (no
  agent), then run install, build and test once in a throwaway ``git clone
  --local``; the source repo is never touched and nothing is stored (package
  caches under ``<factory_home>/caches`` warm up for runs).

A check is ``ok``, ``warn`` (reported, not a failure), ``skip`` or ``fail``.
Doctor passes only when no check fails.
"""

import os
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from factory import secrets
from factory.config import FactoryConfig
from factory.gates.runner import Detected, detect
from factory.install import install_dependencies
from factory.llm.client import LLMClient
from factory.sandbox.commands import CommandResult, execute, tail
from factory.sandbox.env import scrubbed_env

CheckStatus = Literal["ok", "warn", "skip", "fail"]
Which = Callable[[str], str | None]

if TYPE_CHECKING:
    from factory.models import GitHubSource
    from factory.vcs.github import GitHubAPI

REQUIRED_BINARIES = ("git", "rg")
FAILURE_TAIL_LINES = 15
GIT_TIMEOUT_S = 300


@dataclass
class Check:
    name: str
    status: CheckStatus
    detail: str


def passed(checks: list[Check]) -> bool:
    return all(c.status != "fail" for c in checks)


# --- models (AC-1.2) --------------------------------------------------------


def check_models(config: FactoryConfig, client: LLMClient) -> list[Check]:
    used = config.used_models()
    checks: list[Check] = []
    for name, model in config.models.items():
        label = f"model {name}"
        if name not in used:
            checks.append(Check(label, "skip", f"{model.id}: not used by default or roles, not pinged"))
        elif model.tool_mode != "native":
            checks.append(Check(label, "fail", f"{model.id}: tool_mode {model.tool_mode!r} is not built yet"))
        else:
            result = client.ping(name)
            status: CheckStatus = "ok" if result.ok else "fail"
            checks.append(Check(label, status, f"{model.id}: {result.detail} ({result.duration_ms} ms)"))
    return _covered_by_fallbacks(config, client, checks)


def _covered_by_fallbacks(config: FactoryConfig, client: LLMClient, checks: list[Check]) -> list[Check]:
    """A model that did not answer is a warning, not a failure, when every role that
    uses it has another model in its fallback chain that answered (§23.49): a busy
    shared endpoint must not stop a run the fallback can carry."""
    status = {c.name.removeprefix("model "): c.status for c in checks if c.name.startswith("model ")}
    out = []
    for check in checks:
        name = check.name.removeprefix("model ")
        if check.name.startswith("model ") and check.status == "fail" and "tool_mode" not in check.detail:
            roles = [r for r in ("mapper", "analyst", "tester", "planner", "builder", "reviewer", "fixer")
                     if name in client.fallback_chain(config.model_for_role(r))]  # type: ignore[arg-type]
            if roles and all(any(status.get(m) == "ok" for m in client.fallback_chain(config.model_for_role(r)))
                             for r in roles):  # type: ignore[arg-type]
                check = Check(check.name, "warn", check.detail + " (its fallback answered: the run goes on)")
        out.append(check)
    return out


# --- binaries (AC-1.3) ------------------------------------------------------


def playwright_browsers_dir() -> Path:
    custom = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if custom and custom != "0":
        return Path(custom)
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def _has_chromium(directory: Path) -> bool:
    try:
        return any(p.name.startswith("chromium") for p in directory.iterdir())
    except OSError:
        return False


def _binary(name: str, which: Which, required: bool, missing_note: str) -> Check:
    path = which(name)
    if path:
        return Check(f"binary {name}", "ok", path)
    return Check(f"binary {name}", "fail" if required else "warn", f"not found; {missing_note}")


def check_binaries(config: FactoryConfig, which: Which | None = None,
                   browsers_dir: Path | None = None) -> list[Check]:
    which = which or shutil.which
    checks = [_binary(name, which, True, "required") for name in REQUIRED_BINARIES]
    checks.append(_binary("gitleaks", which, False, "optional; the secrets gate uses built-in regexes"))
    opencode = config.uses_engine("opencode")
    checks.append(_binary("opencode", which, opencode,
                          "required by engine opencode" if opencode else "optional; only engine opencode needs it"))
    if config.sandbox.mode == "docker":
        checks.append(_binary("docker", which, True, "required by sandbox.mode docker"))
    browsers = browsers_dir or playwright_browsers_dir()
    if _has_chromium(browsers):
        checks.append(Check("playwright browsers", "ok", str(browsers)))
    else:
        checks.append(Check("playwright browsers", "warn",
                            f"no chromium under {browsers}; UI checks need `playwright install chromium`"))
    return checks


# --- GitHub (AC-1.4) --------------------------------------------------------


def check_github(config: FactoryConfig, source: "GitHubSource | None" = None,
                 api_factory: "Callable[[str], GitHubAPI] | None" = None) -> list[Check]:
    """AC-1.4: a GitHub token is found (which one), it signs in, and it can read the
    target repo and push to where run branches go. Network calls, unlike the rest."""
    from factory.vcs.github import GitHubAPI, GitHubError, find_token, parse_repo

    if source is None and not config.github.enabled:
        return [Check("github", "skip", "local repo (no GitHub clone from setup-repo, github.enabled is false)")]
    try:
        token, where = find_token(config.github)
    except GitHubError as exc:
        return [Check("github token", "fail", str(exc))]
    target = source.upstream if source else str(config.github.upstream)
    try:
        with (api_factory or GitHubAPI)(token) as api:
            login = api.login()
            upstream = api.repo(parse_repo(target))
            push = api.repo(parse_repo(source.push_repo)) if source and source.push_repo != target else upstream
    except GitHubError as exc:
        return [Check("github token", "fail", f"from {where}: {exc}")]
    checks = [Check("github token", "ok", f"from {where}: signed in as {login}"),
              Check("github repo", "ok", f"{target} readable (default branch {upstream.get('default_branch')})")]
    if source is not None:
        can_push = bool((push.get("permissions") or {}).get("push"))
        checks.append(Check("github push", "ok" if can_push else "fail",
                            f"{login} {'can' if can_push else 'cannot'} push to {source.push_repo}"))
    return checks


# --- repo smoke check (AC-1.5) ----------------------------------------------


def _failure_detail(result: CommandResult) -> str:
    if result.error:
        return f"`{result.command}`: {result.error}"
    if result.timed_out:
        return f"`{result.command}`: timed out"
    output = secrets.redact(tail(result.output, FAILURE_TAIL_LINES))
    return f"`{result.command}`: exit {result.exit_code}\n{output}".rstrip()


def _tests_ran(detected: Detected, clone: Path, result: CommandResult) -> bool:
    """True if a failing test command still produced per-test results."""
    pattern = detected.commands.junit_glob
    if pattern:
        return any(clone.glob(pattern))
    if detected.runner == "go":
        return '"Action":"fail"' in result.output and '"Test":' in result.output
    return False


def _install_check(detected: Detected, clone: Path, env: dict[str, str], config: FactoryConfig) -> Check:
    if not detected.install:
        return Check("repo install", "skip", "no lockfile or requirements file: nothing to install")
    limits = config.limits
    result = install_dependencies(clone, list(detected.install), env,
                                  limits.command_timeout_seconds, limits.tool_output_max_lines)
    failed = result.failed
    if failed is None:
        return Check("repo install", "ok", "; ".join(f"`{c}`" for c in detected.install) + ": exit 0")
    return Check("repo install", "fail", _failure_detail(failed))


def _build_check(detected: Detected, run: Callable[[str], CommandResult]) -> Check:
    if not detected.build:
        return Check("repo build", "skip", "no build step detected")
    result = run(detected.build)
    if result.ok:
        return Check("repo build", "ok", f"`{detected.build}`: exit 0")
    return Check("repo build", "fail", _failure_detail(result))


def _test_check(detected: Detected, clone: Path, run: Callable[[str], CommandResult]) -> Check:
    command = detected.commands.test
    if not command:
        return Check("repo tests", "warn", "generic runner: no test command by heuristics; the Mapper finds it at run time")
    result = run(command)
    if result.ok:
        return Check("repo tests", "ok", f"`{command}`: exit 0")
    if result.exit_code is not None and _tests_ran(detected, clone, result):
        return Check("repo tests", "warn",
                     f"`{command}`: tests ran, exit {result.exit_code} (a red baseline is allowed: the ratchet handles it)")
    return Check("repo tests", "fail", _failure_detail(result))


def _clone(repo: Path, target: Path, env: dict[str, str]) -> CommandResult:
    command = f"git clone --local --quiet {shlex.quote(str(repo))} {shlex.quote(str(target))}"
    return execute(command, target.parent, env, GIT_TIMEOUT_S)


def check_repo(config: FactoryConfig, repo: Path) -> list[Check]:
    repo = Path(repo).expanduser().resolve()
    if not (repo / ".git").exists():
        return [Check("repo", "fail", f"{repo}: not a git repository")]
    sandbox_home = config.home_path() / "sandbox_home"
    caches = config.home_path() / "caches"
    timeout = config.limits.command_timeout_seconds
    with tempfile.TemporaryDirectory(prefix="factory-doctor-") as tmp:
        clone = Path(tmp) / "repo"
        cloned = _clone(repo, clone, scrubbed_env(sandbox_home))
        if not cloned.ok:
            return [Check("repo", "fail", _failure_detail(cloned))]
        detected = detect(clone)
        install = _install_check(detected, clone, scrubbed_env(sandbox_home, caches=caches), config)
        env = scrubbed_env(sandbox_home, extra=detected.commands.env, caches=caches, workdir=clone)
        (clone / ".factory").mkdir(exist_ok=True)

        def run(command: str) -> CommandResult:
            return execute(command, clone, env, timeout, config.limits.tool_output_max_lines)

        runner_status: CheckStatus = "warn" if detected.runner == "generic" else "ok"
        checks = [
            Check("repo", "ok", f"{repo} (smoke check in a throwaway clone)"),
            Check("repo runner", runner_status, detected.runner),
            install,
            _build_check(detected, run),
            _test_check(detected, clone, run),
        ]
    return checks


# --- the project's environment and database (§23.47) ----------------------

PG_PACKAGES = {"pg", "pg-promise", "postgres", "pg-pool", "@prisma/client", "prisma", "slonik",
               "@neondatabase/serverless", "@vercel/postgres", "@mikro-orm/postgresql"}
SQL_PACKAGES = {"knex", "sequelize", "typeorm", "drizzle-orm", "kysely", "objection"}
_PY_PG = re.compile(r"(?im)^\s*[\"']?(psycopg2?(?:-binary)?|psycopg\[|asyncpg)")
_ENV_EXAMPLES = (".env.example", ".env.sample", ".env.template", ".env.dist", "example.env")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def uses_postgres(repo: Path) -> str | None:
    """Where the repo shows it uses Postgres (a package, a driver, a compose service), or None."""
    from factory.gates.runner import node_packages, package_deps

    for folder in ["", *node_packages(repo)]:
        deps = package_deps(repo / folder)
        hit = sorted(deps & PG_PACKAGES) or sorted(deps & SQL_PACKAGES)
        if hit:
            return f"{hit[0]} in {folder or '.'}/package.json"
    for path in [*sorted(repo.glob("requirements*.txt")), repo / "pyproject.toml"]:
        if path.is_file() and _PY_PG.search(path.read_text(encoding="utf-8", errors="replace")):
            return f"a Postgres driver in {path.name}"
    for path in sorted(repo.glob("*compose*.y*ml")):
        if "postgres" in path.read_text(encoding="utf-8", errors="replace").lower():
            return f"a postgres service in {path.name}"
    return None


def env_example_names(repo: Path) -> list[str]:
    """Variable NAMES an example env file lists (root and sub-packages). Values are never read."""
    from factory.gates.runner import node_packages

    names: list[str] = []
    for folder in ["", *node_packages(repo)]:
        for file in _ENV_EXAMPLES:
            path = repo / folder / file
            if path.is_file() and not path.is_symlink():
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:200]:
                    match = _ENV_LINE.match(line)
                    if match and match.group(1) not in names:
                        names.append(match.group(1))
    return names


def postgres_endpoint(env: dict[str, str]) -> tuple[str, int] | None:
    from urllib.parse import urlparse

    url = env.get("DATABASE_URL") or env.get("POSTGRES_URL")
    if url:
        parsed = urlparse(url)
        try:
            return parsed.hostname or "localhost", parsed.port or 5432
        except ValueError:
            return parsed.hostname or "localhost", 5432
    if any(env.get(n) for n in ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER")):
        port = env.get("PGPORT", "5432")
        return env.get("PGHOST") or "localhost", int(port) if port.isdigit() else 5432
    return None


def check_project_env(config: FactoryConfig, repo: Path,
                      connect: Callable[..., object] | None = None) -> list[Check]:
    """The variables the project expects (from its example env file) are passed,
    and a Postgres the repo uses is reachable. Names only: never prints a value."""
    import socket

    from factory.sandbox.env import project_env

    repo = Path(repo)
    env = project_env()
    checks: list[Check] = []
    names = env_example_names(repo)
    if names:
        missing = [n for n in names if n not in env]
        checks.append(Check("project env", "warn" if missing else "ok",
                            ("not passed to tests and app: " + ", ".join(missing) + ". Add them to "
                             "sandbox.pass_env (values in ~/.config/factory/secrets.env) or sandbox.env")
                            if missing else f"all {len(names)} variables of the example env file are set"))
    evidence = uses_postgres(repo)
    if evidence is None:
        return checks
    endpoint = postgres_endpoint(env)
    if endpoint is None:
        checks.append(Check("postgres", "warn",
                            f"the repo uses Postgres ({evidence}) but no DATABASE_URL or PG* variable is passed: "
                            "add DATABASE_URL to sandbox.pass_env (value in ~/.config/factory/secrets.env)"))
        return checks
    host, port = endpoint
    if host.startswith("/"):  # a unix socket directory
        ok = Path(host).exists()
        checks.append(Check("postgres", "ok" if ok else "fail", f"socket dir {host} {'exists' if ok else 'missing'}"))
        return checks
    try:
        conn = (connect or socket.create_connection)((host, port), timeout=3)
        close = getattr(conn, "close", None)
        if close:
            close()
    except OSError as exc:
        checks.append(Check("postgres", "fail", f"{host}:{port} is not reachable ({type(exc).__name__}); start "
                            "Postgres first (e.g. sudo systemctl start postgresql)"))
        return checks
    checks.append(Check("postgres", "ok", f"{host}:{port} reachable ({evidence})"))
    return checks


# --- all --------------------------------------------------------------------


def run_doctor(config: FactoryConfig, client: LLMClient, repo: Path | None = None,
               which: Which | None = None, github: "GitHubSource | None" = None) -> list[Check]:
    from factory.vcs.github import read_marker

    checks = check_models(config, client)
    checks += check_binaries(config, which)
    checks += check_github(config, github or (read_marker(repo) if repo is not None else None))
    if repo is not None:
        checks += check_project_env(config, repo)
        checks += check_repo(config, repo)
    return checks
