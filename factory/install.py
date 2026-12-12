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

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.sandbox.commands import CommandResult, execute

LINKED_DIRS = ("node_modules", ".venv")
EXCLUDE_PATTERNS = tuple(f"/{name}" for name in LINKED_DIRS)  # no trailing slash: matches links too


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
    """Symlink the clone's installed dirs into ``worktree``; returns the names linked.
    A name the worktree already has (e.g. a committed ``node_modules``) is left alone."""
    linked: list[str] = []
    for name in LINKED_DIRS:
        source = Path(clone) / name
        target = Path(worktree) / name
        if not source.is_dir() or source.is_symlink() or target.exists() or target.is_symlink():
            continue
        _link_dir(source.resolve(), target)
        linked.append(name)
    return linked


def _link_dir(source: Path, target: Path) -> None:
    try:
        target.symlink_to(source, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi  # symlinks need admin or Developer Mode on Windows; a junction needs neither
        _winapi.CreateJunction(str(source), str(target))


def is_dir_link(path: Path) -> bool:
    """A symlink, or a Windows junction (``is_symlink`` is False for those)."""
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def unlink_dependency_dirs(worktree: Path) -> None:
    """Drop linked dirs before a worktree is deleted, so the delete never follows a
    junction into the clone's real ``.venv`` / ``node_modules``."""
    for name in LINKED_DIRS:
        link = Path(worktree) / name
        if is_dir_link(link):
            os.rmdir(link) if os.name == "nt" else link.unlink()
