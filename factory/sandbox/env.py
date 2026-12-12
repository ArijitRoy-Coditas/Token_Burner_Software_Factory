"""Subprocess environment (SPEC §10.3).

Built from an allowlist, so API keys, GitHub tokens and anything else in the
operator's environment never reach a repo's build scripts or tests.

Package managers keep their caches under ``<factory_home>/caches`` (shared by
every run and worktree), and a workdir's installed ``.venv`` and
``node_modules/.bin`` come first on ``PATH`` (§10.5 install step).
"""

import os
from collections.abc import Mapping
from pathlib import Path

PASS_THROUGH = ("PATH", "LANG", "LC_ALL")
PASS_IF_SET = ("JAVA_HOME", "GOPATH", "NODE_OPTIONS")
if os.name == "nt":  # without SYSTEMROOT, Windows sockets (pip, npm, tests) fail; none of these are secrets
    PASS_IF_SET += ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")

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
# A venv keeps its executables in Scripts/ on Windows, bin/ elsewhere.
VENV_BIN = ".venv/Scripts" if os.name == "nt" else ".venv/bin"
FIXED_VARS = {"TERM": "dumb", "CI": "true", "PYTHONDONTWRITEBYTECODE": "1"}


def cache_env(caches: Path) -> dict[str, str]:
    """Variables pointing every package manager's cache under ``caches``."""
    caches = Path(caches)
    caches.mkdir(parents=True, exist_ok=True)
    env = {name: str(caches / sub) for name, sub in CACHE_DIRS.items()}
    env["MAVEN_OPTS"] = f"-Dmaven.repo.local={caches / 'maven'}"
    env.update(IN_PROJECT_VENVS)
    return env


def workdir_env(workdir: Path, path: str | None) -> dict[str, str]:
    """Put ``workdir``'s installed ``.venv/bin`` and ``node_modules/.bin`` first on
    ``PATH``. With a ``.venv``, also set ``VIRTUAL_ENV`` and put the workdir (and its
    ``src/``) on ``PYTHONPATH``: the venv may hold an editable install of the
    project pointing at the factory clone, and the worktree's code must win."""
    workdir = Path(workdir)
    venv, node_bin = workdir / ".venv", workdir / "node_modules" / ".bin"
    prefix = [str(d) for d in (workdir / VENV_BIN, node_bin) if d.is_dir()]
    env: dict[str, str] = {}
    if prefix:
        env["PATH"] = os.pathsep.join(prefix + ([path] if path else []))
    if venv.is_dir():
        env["VIRTUAL_ENV"] = str(venv)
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
    env.update({"HOME": str(sandbox_home), **FIXED_VARS})
    if caches is not None:
        env.update(cache_env(caches))
    if workdir is not None:
        env.update(workdir_env(workdir, env.get("PATH")))
    if extra:
        env.update(extra)
    return env
