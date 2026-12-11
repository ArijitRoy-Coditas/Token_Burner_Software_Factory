"""Commands for a run that started from an empty project (SPEC §23.17).

An empty project has no build, test or lint command when the Mapper runs, so
``commands.json`` starts empty. As the Builder adds files (``requirements.txt``
with pytest, ``package.json`` with jest, …) code re-detects the commands with the
same runner table (§11.6) and installs the dependencies:

- **in a task worktree, before each gate** (:func:`prepare_worktree`): detect,
  install when the manifests differ from what the run clone has installed, and
  gate with the detected commands. Install runs only after every declared
  dependency passed the plain-spec check (the installer would fetch anything).
- **in the run clone, before each later task** (:func:`refresh_run`): when
  ``baseline.json`` was recorded at an older run-branch commit, detect, install,
  rewrite ``commands.json`` and record the baseline again, so later tasks get the
  ``run`` tool and the ratchet protects the tests earlier tasks added.
- **in the run clone, before the final check** (:func:`install_in_run_clone`):
  detect and install only; the baseline stays as recorded (§23.20).

Only runs with ``commands.new_project`` use this; other runs keep the Mapper's
commands unchanged.
"""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from factory.events import EventWriter
from factory.gates.integrity import is_test_file, manifest_spec_problems, name_status, run_git
from factory.gates.runner import RunEnv, detect, record_baseline, write_test_commands
from factory.install import install_dependencies
from factory.models import Baseline, Commands
from factory.runstore import atomic_write_json
from factory.sandbox.commands import tail, validate_commands

# Files whose content decides what gets installed (§10.5 install detection).
INSTALL_FILES = (
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock",
)
LINKED = ("node_modules", ".venv")
INSTALL_TAIL_LINES = 40


def _install_files(workdir: Path) -> list[Path]:
    files = [workdir / name for name in INSTALL_FILES if (workdir / name).is_file()]
    return files + sorted(p for p in workdir.glob("requirements*.txt") if p.is_file())


def fingerprint(workdir: Path) -> str:
    """Hash of the install-relevant files (names and contents)."""
    digest = hashlib.sha256()
    for path in _install_files(workdir):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def unsafe_specs(workdir: Path) -> list[str]:
    """Every dependency in the manifests that is not a plain name and version."""
    problems: list[str] = []
    for path in _install_files(workdir):
        if path.name in ("package.json", "pyproject.toml") or path.name.startswith("requirements"):
            text = path.read_text(encoding="utf-8", errors="replace")
            problems += [f"{path.name}: {p}" for p in manifest_spec_problems(path.name, text)]
    return problems


def detect_commands(workdir: Path, current: Commands) -> Commands:
    """``current`` with runner, install, build and test commands re-detected from
    ``workdir``. Lint/start/ui settings are kept."""
    detected = detect(workdir)
    updated = current.model_copy(update={
        "runner": detected.runner, "install": list(detected.install),
        "build": detected.build, "test": None, "test_single": None,
    })
    return write_test_commands(updated)


@dataclass
class Prepared:
    commands: Commands
    fingerprint: str | None  # manifests installed in the worktree (None = uses the clone's)
    problem: str | None = None  # a reason the gate cannot check the work; sent to the Builder


def prepare_worktree(worktree: Path, repo: Path, base: str, current: Commands, *, installed: str | None,
                     install_env: Mapping[str, str], git_env: Mapping[str, str], timeout: float,
                     events: EventWriter | None = None, task_id: str | None = None) -> Prepared:
    """Detect commands in ``worktree`` and install its dependencies if needed."""
    commands = detect_commands(worktree, current)
    if validate_commands(commands):
        return Prepared(current, installed, None)  # never happens with the fixed table; keep the old ones
    fp = fingerprint(worktree)
    if commands.install and fp not in (installed, fingerprint(repo)):
        problems = unsafe_specs(worktree)
        if problems:  # the integrity check reports them; never hand them to an installer
            return Prepared(commands, installed, None)
        for name in LINKED:  # a fresh install of the worktree's own (the clone's stays untouched)
            if (worktree / name).is_symlink():
                (worktree / name).unlink()
        result = install_dependencies(worktree, list(commands.install), install_env, timeout,
                                      exclude=False)
        if events is not None:
            events.emit("dependency", task=task_id, detail={**result.event_detail(), "new_project": True})
        if not result.ok:
            failed = result.failed
            output = tail(failed.output, INSTALL_TAIL_LINES) if failed else ""
            return Prepared(commands, None, "Installing the project's dependencies failed "
                            f"({failed.command if failed else '?'}):\n{output}\n"
                            "Fix the manifest (plain package names and versions that exist), then finish.")
        installed = fp
    if not commands.test and _tests_added(worktree, base, git_env):
        return Prepared(commands, installed, (
            "You added tests, but the factory cannot tell how to run them, so nothing checks your work. "
            "Declare the test runner as a dependency: pytest in requirements.txt for Python, or jest/vitest "
            "in package.json devDependencies for JavaScript. Then finish."))
    return Prepared(commands, installed, None)


def _tests_added(worktree: Path, base: str, env: Mapping[str, str]) -> bool:
    return any(c.status in ("A", "M", "R", "C") and is_test_file(c.path, "generic")
               for c in name_status(worktree, base, env))


def install_in_run_clone(repo: Path, commands: Commands, *, install_env: Mapping[str, str], timeout: float,
                         max_lines: int, events: EventWriter | None = None) -> Commands:
    """Re-detect the commands in the run clone and install its dependencies
    there (plain specs only). Used before each later task and by the final check,
    which must not re-record the baseline (that would make its ratchet vacuous)."""
    updated = detect_commands(repo, commands)
    if validate_commands(updated):
        updated = commands
    if updated.install and not unsafe_specs(repo):
        result = install_dependencies(repo, list(updated.install), install_env, timeout, max_lines)
        if events is not None:
            events.emit("dependency", station="build", detail={**result.event_detail(), "new_project": True})
    return updated


def refresh_run(repo: Path, commands: Commands, baseline: Baseline, *, commands_path: Path,
                baseline_path: Path, install_env: Mapping[str, str], test_env_for, git_env: Mapping[str, str],
                timeout: float, max_lines: int, events: EventWriter | None = None) -> tuple[Commands, Baseline]:
    """Bring ``commands.json`` and ``baseline.json`` up to the run clone's HEAD.
    No-op when the baseline was recorded at HEAD. ``test_env_for(repo)`` builds
    the test env after the install (it puts the new ``.venv`` on PATH)."""
    head = run_git(repo, ["rev-parse", "HEAD"], git_env).stdout.strip()
    if not head or baseline.head == head:
        return commands, baseline
    updated = install_in_run_clone(repo, commands, install_env=install_env, timeout=timeout,
                                   max_lines=max_lines, events=events)
    fresh = record_baseline(updated, RunEnv(repo, test_env_for(repo), timeout, max_lines))
    fresh = fresh.model_copy(update={"head": head})
    atomic_write_json(commands_path, updated)
    atomic_write_json(baseline_path, fresh)
    if events is not None:
        events.emit("decision", station="build", detail={
            "decision": "new project: commands and baseline refreshed", "runner": updated.runner,
            "test": updated.test, "build": updated.build, "baseline_passing": len(fresh.passing_tests),
        })
    return updated, fresh
