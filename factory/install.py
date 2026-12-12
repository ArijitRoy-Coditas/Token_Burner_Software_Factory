"""Dependency install step (SPEC §10.5, §12).

Orchestrator code, never an agent. Once per run, before the baseline, the
``commands.json`` ``install`` commands run on the factory's own clone
(``workspace/<run_id>/repo``) with the scrubbed env and shared package caches
(§10.3). Every worktree created later (task, tester, red, gate) gets symlinks to
the clone's ``node_modules`` and ``.venv`` instead of installing again.

The links are excluded in the clone's ``.git/info/exclude`` (shared by all its
worktrees): a ``node_modules/`` ignore pattern does not match a symlink, so
without this the commit before each gate (§11.1) would commit the link.
"""

import json
import shlex
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.sandbox.commands import CommandResult, execute

LINKED_DIRS = ("node_modules", ".venv")
# No trailing slash: matches links too. The bare ``node_modules`` covers the links
# into sub-packages (server/node_modules …).
EXCLUDE_PATTERNS = (*(f"/{name}" for name in LINKED_DIRS), "node_modules")


@dataclass
class InstallResult:
    results: list[CommandResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results)

    @property
    def failed(self) -> CommandResult | None:
        return next((r for r in self.results if not r.ok), None)

    def event_detail(self) -> dict[str, Any]:
        """``detail`` of the ``dependency`` event the orchestrator writes (§6.10)."""
        failed = self.failed
        return {
            "action": "install",
            "ok": self.ok,
            "commands": [r.command for r in self.results],
            "failed": None if failed is None else {
                "command": failed.command, "exit_code": failed.exit_code,
                "timed_out": failed.timed_out, "error": failed.error, "output": failed.output,
            },
        }


def exclude_linked_dirs(clone: Path) -> None:
    """Add the linked dirs to ``<clone>/.git/info/exclude`` (idempotent)."""
    git_dir = Path(clone) / ".git"
    if not git_dir.is_dir():
        raise ValueError(f"{clone}: not a git clone with a .git directory")
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    missing = [p for p in EXCLUDE_PATTERNS if p not in text.splitlines()]
    if missing:
        sep = "" if not text or text.endswith("\n") else "\n"
        exclude.write_text(text + sep + "\n".join(missing) + "\n", encoding="utf-8")


# §23.53 A JS install cut off half-way (timeout kill, Ctrl-C, run restarted) leaves
# ``node_modules`` with empty package.json files and missing files; from then on every
# ``npm install`` fails ("Invalid Version:") and no agent can repair it (no shell, no rm).
_JS_INSTALLERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_FOLDER_FLAGS = frozenset({"--prefix", "--dir", "--cwd"})
_CORRUPT_SIGNS = (
    "Invalid Version", "Unexpected end of JSON", "EJSONPARSE", "ENOTEMPTY", "EEXIST",
    "Cannot find module", "ENOENT", "ERR_PNPM_", "Tarball", "integrity checksum failed",
)


def js_install_folder(command: str, cwd: Path) -> Path | None:
    """The folder whose ``node_modules`` a JS install command fills; None for other commands."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or Path(argv[0]).name not in _JS_INSTALLERS:
        return None
    for flag, value in zip(argv, argv[1:]):
        if flag in _FOLDER_FLAGS:
            return Path(cwd) / value
    return Path(cwd)


def broken_node_modules(folder: Path) -> str | None:
    """Name of an installed package whose package.json is empty or not JSON, else None."""
    modules = Path(folder) / "node_modules"
    if not modules.is_dir():
        return None
    for manifest in [*modules.glob("*/package.json"), *modules.glob("@*/*/package.json")]:
        try:
            json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return manifest.parent.relative_to(modules).as_posix()
    return None


def reset_node_modules(folder: Path) -> bool:
    """Remove ``folder/node_modules`` (a link is only unlinked: the clone keeps its copy)."""
    modules = Path(folder) / "node_modules"
    if modules.is_symlink():
        modules.unlink()
        return True
    if not modules.is_dir():
        return False
    shutil.rmtree(modules, ignore_errors=True)
    return not modules.exists()


def run_install(
    command: str, cwd: Path, env: Mapping[str, str], timeout: float, max_lines: int = 200,
) -> CommandResult:
    """``execute`` for an install command, healing a broken ``node_modules`` (§23.53):
    cleared before the install when a package manifest is broken, and cleared and
    retried once when the install fails with a sign of a half-written tree."""
    folder = js_install_folder(command, cwd)
    if folder is not None and broken_node_modules(folder):
        reset_node_modules(folder)
    result = execute(command, Path(cwd), env, timeout, max_lines)
    if (folder is None or result.ok or result.timed_out
            or not any(sign in result.output for sign in _CORRUPT_SIGNS)):
        return result
    if not reset_node_modules(folder):
        return result
    return execute(command, Path(cwd), env, timeout, max_lines)


def install_dependencies(
    clone: Path, commands: list[str], env: Mapping[str, str], timeout: float, max_lines: int = 200,
    *, exclude: bool = True,
) -> InstallResult:
    """Run ``commands`` in order in ``clone``, stopping at the first failure.
    A failed install does not stop the run: the baseline records what works.
    ``exclude=False`` for a task worktree (its ``.git`` is a file; commit-before-gate
    excludes the dependency dirs there, §11.1)."""
    if exclude:
        exclude_linked_dirs(clone)
    result = InstallResult()
    for command in commands:
        outcome = run_install(command, Path(clone), env, timeout, max_lines)
        result.results.append(outcome)
        if not outcome.ok:
            break
    return result


def link_dependency_dirs(clone: Path, worktree: Path) -> list[str]:
    """Symlink the clone's installed dirs into ``worktree``; returns the paths linked.
    Besides the root ``node_modules``/``.venv``, each installed ``node_modules`` of a
    sub-package (``server/``, ``client/``, ``apps/web`` …, see ``node_packages``) is
    linked when the worktree has that folder. A path the worktree already has (e.g. a
    committed ``node_modules``) is left alone."""
    from factory.gates.runner import node_packages

    linked: list[str] = []
    names = [*LINKED_DIRS, *(f"{d}/node_modules" for d in nested_package_dirs(clone, node_packages))]
    for name in names:
        source = Path(clone) / name
        target = Path(worktree) / name
        if not source.is_dir() or source.is_symlink() or target.exists() or target.is_symlink():
            continue
        if not target.parent.is_dir():
            continue
        target.symlink_to(source.resolve(), target_is_directory=True)
        linked.append(name)
    return linked


def nested_package_dirs(clone: Path, finder) -> list[str]:  # noqa: ANN001 - node_packages
    """Folders whose ``node_modules`` to link: the install folders, plus workspace
    packages with their own (non-hoisted) ``node_modules`` (depth ≤ 2)."""
    clone = Path(clone)
    dirs = list(finder(clone))
    for modules in sorted(clone.glob("*/node_modules")) + sorted(clone.glob("*/*/node_modules")):
        rel = modules.parent.relative_to(clone).as_posix()
        if rel.split("/")[0] != "node_modules" and not rel.startswith(".") and rel not in dirs:
            dirs.append(rel)
    return dirs
