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
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from factory import secrets
from factory.config import FactoryConfig
from factory.gates.runner import Detected, detect
from factory.install import install_dependencies
from factory.llm.client import LLMClient
from factory.sandbox.commands import CommandResult, execute, tail
from factory.sandbox.env import scrubbed_env

CheckStatus = Literal["ok", "warn", "skip", "fail"]
Which = Callable[[str], str | None]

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
    return checks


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


def check_github(config: FactoryConfig) -> list[Check]:
    if not config.github.enabled:
        return [Check("github", "skip", "github.enabled is false")]
    return [Check("github", "fail", "run token check (AC-1.4) is not built until M10; set github.enabled: false")]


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


# --- all --------------------------------------------------------------------


def run_doctor(config: FactoryConfig, client: LLMClient, repo: Path | None = None,
               which: Which | None = None) -> list[Check]:
    checks = check_models(config, client)
    checks += check_binaries(config, which)
    checks += check_github(config)
    if repo is not None:
        checks += check_repo(config, repo)
    return checks
