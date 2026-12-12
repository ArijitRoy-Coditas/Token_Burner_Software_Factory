"""Requested-dependency installation (SPEC §10.5), used by the build loop.

A Builder's ``request_dependency`` is checked and installed by **code** during the
run. Because ``node_modules``/``.venv`` are shared symlinks into the clone (§10.5),
the worktree's link is first replaced with its own copy so the clone and other
worktrees are unaffected, then the ecosystem's add command runs in the worktree.

Before anything runs, code checks the request (§10.5): ``name`` must be a plain
registry package name and ``version`` a plain version or range. Anything else — an
option (``--registry=…``, ``-r file``), a URL or VCS spec (``git+https://…``), a
local path (``file:…``, ``../x``) or an alias (``npm:other``) — is refused, because
the installer would fetch and run arbitrary code (install scripts) outside the
named-command policy (§10.2). Python packages install only into the project's
``.venv``; with no ``.venv`` the request is refused rather than touching the system
Python. Registry-existence, forbidden-by-standards and typosquatting checks are
M6/M12. Installs need the network, so the offline tests only exercise the checks.
"""

import re
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from factory.install import run_install
from factory.sandbox.commands import execute, tail

if TYPE_CHECKING:
    from factory.stations.builder import BuildContext

_ADD_TAIL_LINES = 20


def _copy_before_add(worktree: Path, name: str) -> None:
    """Replace a shared symlinked dependency dir with a real per-worktree copy."""
    link = worktree / name
    if link.is_symlink():
        source = link.resolve()
        link.unlink()
        if source.is_dir():
            shutil.copytree(source, link, symlinks=True)


# npm: optional @scope/, lowercase URL-safe name, no leading dot/underscore/dash.
_NPM_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
# PEP 508 distribution name (no extras, markers or URLs).
_PY_NAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")
# A version or simple range: no ':' or '/' (URL/alias/path specs), no spaces or options.
_VERSION = re.compile(r"^[\^~]?[0-9A-Za-z][0-9A-Za-z.+*-]*$")
_MAX_NAME_LEN = 214  # npm's limit; generous for PyPI


class RejectedRequest(ValueError):
    """A dependency request that must not reach an installer."""


def _ecosystem(worktree: Path) -> str | None:
    if (worktree / "package.json").is_file():
        return "node"
    if (worktree / ".venv").exists() or (worktree / "pyproject.toml").is_file() \
            or any(worktree.glob("requirements*.txt")):
        return "python"
    return None


def check_request(ecosystem: str, name: str, version: str | None) -> None:
    """Raise :class:`RejectedRequest` unless ``name``/``version`` are a plain
    registry package and version for ``ecosystem`` (§10.5)."""
    pattern = _NPM_NAME if ecosystem == "node" else _PY_NAME
    if len(name) > _MAX_NAME_LEN or not pattern.fullmatch(name):
        raise RejectedRequest(
            f"{name!r} is not a plain {'npm' if ecosystem == 'node' else 'PyPI'} package name "
            "(options, URLs, paths and aliases are not allowed)"
        )
    if version is not None and not _VERSION.fullmatch(version):
        raise RejectedRequest(
            f"version {version!r} is not a plain version or range (URLs, paths, tags with ':' or '/' are not allowed)"
        )


def _add_command(worktree: Path, ecosystem: str, name: str, version: str | None) -> tuple[str, str]:
    """(command, dependency dir to un-share) for a request that passed ``check_request``."""
    if ecosystem == "node":
        spec = f"{name}@{version}" if version else name
        if (worktree / "pnpm-lock.yaml").is_file():
            return f"pnpm add {shlex.quote(spec)}", "node_modules"
        if (worktree / "yarn.lock").is_file():
            return f"yarn add {shlex.quote(spec)}", "node_modules"
        if not any((worktree / n).is_file() for n in ("package-lock.json", "npm-shrinkwrap.json")):
            # No lockfile yet: never create one (a lockfile is protected, and the Builder
            # could not remove it again; live run 20261212-113629, §23.49).
            return f"npm install --no-package-lock --no-audit --no-fund {shlex.quote(spec)}", "node_modules"
        return f"npm install --no-audit --no-fund {shlex.quote(spec)}", "node_modules"
    if not (worktree / ".venv").exists():
        raise RejectedRequest(
            "this Python project has no .venv, and the factory never installs into the system Python"
        )
    pip_spec = f"{name}=={version}" if version else name
    return f".venv/bin/python -m pip install {shlex.quote(pip_spec)}", ".venv"


def _package_folder(worktree: Path, folder: str | None) -> tuple[Path | None, str]:
    """Where a JS package goes: the repo root, or one of its sub-packages (``node_packages``,
    names already restricted to safe characters). (None, why) when it cannot be decided."""
    from factory.gates.runner import node_packages

    packages = node_packages(worktree)
    if folder:
        if folder not in packages:
            return None, (f"folder {folder!r} is not a package of this repo"
                          + (f"; its packages are: {', '.join(packages)}" if packages else ""))
        return worktree / folder, ""
    if (worktree / "package.json").is_file() or not packages:
        return worktree, ""
    if len(packages) == 1:
        return worktree / packages[0], ""
    return None, f"this repo has several packages ({', '.join(packages)}): call again with folder"


def install_requested(
    ctx: "BuildContext", worktree: Path, env: Mapping[str, str], name: str, version: str | None,
    folder: str | None = None,
) -> tuple[str, bool]:
    """Try to install ``name`` in ``worktree`` (or its sub-package ``folder``, §23.48).
    Returns (message for the model, installed?)."""
    if folder or _ecosystem(worktree) is None:  # never reroute a Python repo's request to a JS folder
        target, why = _package_folder(worktree, folder)
        if target is None:
            return f"request_dependency: {why}.", False
        worktree = target
    ecosystem = _ecosystem(worktree)
    if ecosystem is None:
        return (f"request_dependency: could not determine how to install {name!r} for this stack; "
                "proceed without it or mark the task blocked.", False)
    try:
        check_request(ecosystem, name, version)
        command, share_dir = _add_command(worktree, ecosystem, name, version)
    except RejectedRequest as exc:
        return (f"request_dependency: refused: {exc}. Proceed without it or mark the task blocked.", False)
    try:
        _copy_before_add(worktree, share_dir)
    except OSError as exc:
        return (f"request_dependency: could not prepare the worktree for {name!r}: {exc}", False)
    result = run_install(command, worktree, env, ctx.config.limits.command_timeout_seconds,
                     ctx.config.limits.tool_output_max_lines)
    if result.ok:
        return (f"installed {name}{'@' + version if version else ''}; you can import it now.", True)
    return (f"request_dependency: install of {name!r} failed:\n{tail(result.output, _ADD_TAIL_LINES)}", False)
