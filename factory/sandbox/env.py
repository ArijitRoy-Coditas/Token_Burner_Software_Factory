"""Subprocess environment (SPEC §10.3).

Built from an allowlist, so API keys, GitHub tokens and anything else in the
operator's environment never reach a repo's build scripts or tests.

Package managers keep their caches under ``<factory_home>/caches`` (shared by
every run and worktree), and a workdir's installed ``.venv`` and
``node_modules/.bin`` come first on ``PATH`` (§10.5 install step).
"""

import os
import threading
from collections.abc import Mapping
from pathlib import Path

PASS_THROUGH = ("PATH", "LANG", "LC_ALL")
PASS_IF_SET = ("JAVA_HOME", "GOPATH", "NODE_OPTIONS")

# env var -> subdirectory of the caches dir
CACHE_DIRS = {
    "npm_config_cache": "npm",
    "npm_config_store_dir": "pnpm-store",  # pnpm reads npm_config_* settings
    "YARN_CACHE_FOLDER": "yarn",
    "BUN_INSTALL_CACHE_DIR": "bun",
    "PIP_CACHE_DIR": "pip",
    "UV_CACHE_DIR": "uv",
    "POETRY_CACHE_DIR": "poetry",
    "GOMODCACHE": "go/mod",
    "GOCACHE": "go/build",
    "GRADLE_USER_HOME": "gradle",
}
# Keep virtualenvs in the project (``.venv``) so they can be linked into worktrees.
IN_PROJECT_VENVS = {"POETRY_VIRTUALENVS_IN_PROJECT": "true", "PIPENV_VENV_IN_PROJECT": "1"}
# Always set. PYTHONDONTWRITEBYTECODE: a gate's .pyc left in a worktree is trusted
# by Python on a whole-second mtime + size check, so a quick same-size edit would
# be tested as stale code; it would also be committed by commit-before-gate.
FIXED_VARS = {"TERM": "dumb", "CI": "true", "PYTHONDONTWRITEBYTECODE": "1"}


# The project's own variables (config ``sandbox.pass_env`` / ``sandbox.env``, §23.47),
# e.g. DATABASE_URL for a Postgres test database. Set once per process by
# ``apply_project_env``; every scrubbed env (agent commands, gates, QA's app) gets them.
_project_env: dict[str, str] = {}
_project_lock = threading.Lock()


def apply_project_env(config: "FactoryConfig") -> dict[str, str]:  # noqa: F821
    """Load the configured project variables for every later ``scrubbed_env``.
    Returns the names and values set (values only for the caller's own use)."""
    from factory import secrets

    values = {**secrets.passthrough_env(config.sandbox.pass_env), **config.sandbox.env}
    global _npmrc
    with _project_lock:
        _project_env.clear()
        _project_env.update(values)
        _npmrc = Path(config.sandbox.npmrc).expanduser() if config.sandbox.npmrc else None
    return dict(values)


_npmrc: Path | None = None


def _place_npmrc(sandbox_home: Path) -> None:
    """Copy the operator's .npmrc (private registry token) into the factory's HOME."""
    with _project_lock:
        source = _npmrc
    if source is None or not source.is_file():
        return
    target = Path(sandbox_home) / ".npmrc"
    try:
        text = source.read_bytes()
        if not target.is_file() or target.read_bytes() != text:
            target.write_bytes(text)
            target.chmod(0o600)
    except OSError:
        pass


def project_env() -> dict[str, str]:
    with _project_lock:
        return dict(_project_env)


def cache_env(caches: Path) -> dict[str, str]:
    """Variables pointing every package manager's cache under ``caches``."""
    caches = Path(caches)
    caches.mkdir(parents=True, exist_ok=True)
    env = {name: str(caches / sub) for name, sub in CACHE_DIRS.items()}
    env["MAVEN_OPTS"] = f"-Dmaven.repo.local={caches / 'maven'}"
    env.update(IN_PROJECT_VENVS)
    return env


PYTHON_PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg")


def workdir_env(workdir: Path, path: str | None) -> dict[str, str]:
    """Put ``workdir``'s installed ``.venv/bin`` and ``node_modules/.bin`` first on
    ``PATH``. With a ``.venv``, also set ``VIRTUAL_ENV``. With a ``.venv`` or a Python
    project file (PYTHON_PROJECT_FILES), put the workdir (and its ``src/``) on
    ``PYTHONPATH``: the venv may hold an editable install of the project pointing
    at the factory clone, and the worktree's code must win; a project with nothing
    to install has no venv, and its tests must still import it, as
    ``python -m pytest`` would (§23.41)."""
    workdir = Path(workdir)
    venv, node_bin = workdir / ".venv", workdir / "node_modules" / ".bin"
    prefix = [str(d) for d in (venv / "bin", node_bin) if d.is_dir()]
    env: dict[str, str] = {}
    if prefix:
        env["PATH"] = os.pathsep.join(prefix + ([path] if path else []))
    if venv.is_dir():
        env["VIRTUAL_ENV"] = str(venv)
    if venv.is_dir() or any((workdir / name).is_file() for name in PYTHON_PROJECT_FILES):
        roots = [workdir / "src", workdir] if (workdir / "src").is_dir() else [workdir]
        env["PYTHONPATH"] = os.pathsep.join(str(r) for r in roots)
    return env


def scrubbed_env(
    sandbox_home: Path,
    extra: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
    *,
    caches: Path | None = None,
    workdir: Path | None = None,
) -> dict[str, str]:
    """Allowlisted env with HOME set to ``sandbox_home`` (created if missing).
    ``extra`` holds adapter variables (e.g. JEST_JUNIT_OUTPUT_DIR). ``caches``
    (``<factory_home>/caches``) shares package caches; ``workdir`` adds its
    installed tools (build the env after the install step has run)."""
    source = os.environ if source is None else source
    Path(sandbox_home).mkdir(parents=True, exist_ok=True)
    env = {name: source[name] for name in PASS_THROUGH + PASS_IF_SET if source.get(name)}
    env.update(project_env())
    _place_npmrc(Path(sandbox_home))
    env.update({"HOME": str(sandbox_home), **FIXED_VARS})
    if caches is not None:
        env.update(cache_env(caches))
    if workdir is not None:
        env.update(workdir_env(workdir, env.get("PATH")))
    if extra:
        env.update(extra)
    return env
