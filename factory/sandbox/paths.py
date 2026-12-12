"""Path policy (SPEC §10.1).

For every path argument an agent passes to a tool:

- **Reads** resolve with ``os.path.realpath`` relative to ``job.workdir``;
  the result must stay inside ``workdir``.
- **Writes** resolve relative to ``job.write_base``; the result must stay
  inside ``write_base``.
- Absolute paths (and Windows ``C:`` / ``\\`` paths) are rejected outright.
- ``realpath`` resolves symlinks, so a symlink pointing outside the base lands
  outside it and is rejected like any other escape.
- ``.env*`` files and files that look like secrets (private keys, ``.netrc``…)
  are denied for **both** read and write.
- A fixed set of files is denied for **write**: ``.git``, GitHub workflows,
  other CI files, lockfiles, test-runner config and existing snapshots. Sections
  inside otherwise-editable files (``package.json`` scripts, ``[tool.pytest]`` in
  ``pyproject.toml``, manifest dependency blocks) cannot be caught by a path
  check; the integrity gate (§11.3) enforces those on the diff.

Every rejection raises :class:`Denied`; the tool layer turns it into
``DENIED: <reason>`` for the model and logs a ``tool_denied`` event.
"""

import os
import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath

__all__ = [
    "Denied",
    "is_secret_file",
    "deny_write_reason",
    "resolve_read",
    "resolve_write",
]


class Denied(Exception):
    """A tool argument broke a sandbox policy. The message is shown to the model."""


# --- secret files (read and write denied, §10.1) --------------------------

_SECRET_BASENAMES = frozenset({
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".netrc", "_netrc", ".pgpass", ".pypirc", ".npmrc",
})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".pkcs12", ".keystore", ".jks")


ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist", "example.env",
                           ".env.defaults"})


def is_secret_file(name: str) -> bool:
    """True for ``.env*`` files, private keys and other credential files."""
    lower = name.lower()
    if lower in ENV_TEMPLATES:
        return False  # committed templates with placeholder values, not secrets (§23.49)
    if lower.startswith(".env") or lower.endswith(".env"):
        return True
    if name in _SECRET_BASENAMES:
        return True
    return lower.endswith(_SECRET_SUFFIXES)


def _reject_secret(target: Path) -> None:
    if is_secret_file(target.name):
        raise Denied(f"reads and writes of secret files are not allowed: {target.name!r}")
    if ".ssh" in target.parts:
        raise Denied("the .ssh directory is not accessible")


# --- always-deny writes (§10.1) -------------------------------------------

_CI_BASENAMES = frozenset({".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml"})
_TEST_CONFIG_BASENAMES = frozenset({"pytest.ini", "tox.ini", "setup.cfg"})
_LOCKFILES = frozenset({
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "poetry.lock", "Pipfile.lock", "uv.lock", "go.sum", "Cargo.lock", "composer.lock",
    "Gemfile.lock", "gradle.lockfile",
})
_TEST_CONFIG_RE = re.compile(r"^(?:jest|vitest)\.config(?:\.[\w-]+)?$")


def _adjacent(parts: tuple[str, ...], first: str, second: str) -> bool:
    return any(parts[i] == first and parts[i + 1] == second for i in range(len(parts) - 1))


def deny_write_reason(rel: PurePosixPath) -> str | None:
    """Why ``rel`` (relative, inside the write base) may never be written, or None."""
    parts = rel.parts
    name = rel.name
    if ".git" in parts:
        return "writes inside .git are not allowed"
    if _adjacent(parts, ".github", "workflows"):
        return "writes to GitHub workflow files are not allowed"
    if ".circleci" in parts:
        return "writes to CircleCI config are not allowed"
    if name in _CI_BASENAMES:
        return f"writes to CI config {name!r} are not allowed"
    if name in _LOCKFILES:
        return f"lockfile {name!r} is changed only by the orchestrator"
    if name in _TEST_CONFIG_BASENAMES or _TEST_CONFIG_RE.match(name):
        return f"test-runner configuration {name!r} is protected"
    if "__snapshots__" in parts or name.endswith(".snap"):
        return "existing snapshot files are protected"
    return None


# --- resolution -----------------------------------------------------------


def _reject_absolute(raw: str) -> None:
    if not raw or not raw.strip():
        raise Denied("empty path")
    if PurePosixPath(raw).is_absolute() or raw.startswith("\\") or re.match(r"^[A-Za-z]:", raw):
        raise Denied(f"absolute paths are not allowed: {raw!r}")


def _resolve_within(base: Path, raw: str) -> tuple[Path, PurePosixPath]:
    """Realpath of ``base/raw``, guaranteed inside ``base``; also the relative path."""
    base_real = Path(os.path.realpath(base))
    target = Path(os.path.realpath(base_real / raw))
    if target != base_real and base_real not in target.parents:
        raise Denied(f"path escapes the allowed directory: {raw!r}")
    rel = PurePosixPath(target.relative_to(base_real).as_posix()) if target != base_real else PurePosixPath()
    return target, rel


def resolve_read(workdir: Path, raw: str) -> Path:
    """Absolute real path for a read under ``workdir``. Raises :class:`Denied`."""
    _reject_absolute(raw)
    target, _ = _resolve_within(workdir, raw)
    _reject_secret(target)
    return target


TEST_CONFIG_REASON = "test-runner configuration"


def resolve_write(write_base: Path, raw: str,
                  may_create: "Callable[[PurePosixPath, str], bool] | None" = None) -> Path:
    """Absolute real path for a write under ``write_base``. Raises :class:`Denied`.
    ``may_create(rel, reason)`` may lift a protection (a new project creating its
    test-runner config, §23.49); secrets and escapes are never lifted."""
    _reject_absolute(raw)
    target, rel = _resolve_within(write_base, raw)
    _reject_secret(target)
    reason = deny_write_reason(rel)
    if reason and not (may_create is not None and may_create(rel, reason)):
        raise Denied(reason)
    return target
