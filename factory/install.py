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
        outcome = execute(command, Path(clone), env, timeout, max_lines)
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
