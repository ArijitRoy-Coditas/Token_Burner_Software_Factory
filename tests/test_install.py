"""Dependency install step and worktree links (SPEC §10.5, §12)."""

import subprocess
import sys
from pathlib import Path

import pytest

from factory.install import exclude_linked_dirs, install_dependencies, link_dependency_dirs
from factory.sandbox.env import scrubbed_env

PY = sys.executable
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def _clone(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / ".gitignore").write_text("node_modules/\n.venv/\n")  # the usual patterns: dirs only
    (path / "a.txt").write_text("a")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run([*GIT, "add", "-A"], cwd=path, check=True)
    subprocess.run([*GIT, "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _status(path: Path) -> str:
    return subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=path,
                          check=True, capture_output=True, text=True).stdout


def test_install_runs_commands_in_order_in_the_clone(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "repo")
    commands = [f"{PY} -c \"import os; os.makedirs('node_modules/x')\"",
                f"{PY} -c \"import os; os.makedirs('.venv/bin')\""]
    result = install_dependencies(clone, commands, scrubbed_env(tmp_path / "home"), timeout=60)
    assert result.ok and [r.command for r in result.results] == commands
    assert (clone / "node_modules" / "x").is_dir() and (clone / ".venv" / "bin").is_dir()
    assert result.event_detail() == {"action": "install", "ok": True, "commands": commands, "failed": None}


def test_install_stops_at_first_failure(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "repo")
    marker = tmp_path / "ran"
    commands = [f"{PY} -c \"raise SystemExit(3)\"", f"touch {marker}"]
    result = install_dependencies(clone, commands, scrubbed_env(tmp_path / "home"), timeout=60)
    assert not result.ok and len(result.results) == 1 and not marker.exists()
    assert result.event_detail()["failed"]["exit_code"] == 3


def test_install_never_uses_a_shell(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "repo")
    marker = tmp_path / "pwned"
    result = install_dependencies(clone, [f"echo x; touch {marker}"], {"PATH": "/usr/bin:/bin"}, timeout=10)
    assert result.ok and not marker.exists()


def test_exclude_is_idempotent(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "repo")
    exclude = clone / ".git" / "info" / "exclude"
    exclude.write_text("# keep me")  # no trailing newline
    exclude_linked_dirs(clone)
    exclude_linked_dirs(clone)
    assert exclude.read_text().splitlines() == ["# keep me", "/node_modules", "/.venv"]


def test_exclude_needs_a_git_dir(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        exclude_linked_dirs(tmp_path)


def test_worktree_links_are_never_committed(tmp_path: Path) -> None:
    """A symlink does not match ``node_modules/``; the exclude file must catch it."""
    clone = _clone(tmp_path / "repo")
    (clone / "node_modules" / "left-pad").mkdir(parents=True)
    (clone / ".venv" / "bin").mkdir(parents=True)
    wt = tmp_path / "wt" / "T1"
    subprocess.run([*GIT, "worktree", "add", "-q", "-b", "t1", str(wt)], cwd=clone, check=True)

    (wt / "node_modules").symlink_to(clone / "node_modules")
    assert "node_modules" in _status(wt)  # the failure this guards against
    (wt / "node_modules").unlink()

    install_dependencies(clone, [], {}, timeout=10)  # writes the exclude even with nothing to run
    assert link_dependency_dirs(clone, wt) == ["node_modules", ".venv"]
    assert (wt / "node_modules").is_symlink() and (wt / "node_modules" / "left-pad").is_dir()
    assert (wt / ".venv").resolve() == (clone / ".venv").resolve()
    assert _status(wt) == "" and _status(clone) == ""
    subprocess.run([*GIT, "add", "-A"], cwd=wt, check=True)
    assert _status(wt) == ""  # `git add -A` before a gate stages nothing


def test_link_skips_missing_and_existing(tmp_path: Path) -> None:
    clone = _clone(tmp_path / "repo")
    (clone / "node_modules").mkdir()
    wt = tmp_path / "wt"
    (wt / "node_modules").mkdir(parents=True)  # e.g. committed in the repo
    assert link_dependency_dirs(clone, wt) == []  # node_modules exists, no .venv in the clone
    assert not (wt / "node_modules").is_symlink() and not (wt / ".venv").exists()
    assert link_dependency_dirs(clone, wt) == []  # idempotent


def test_baseline_test_env_is_built_after_the_install(tmp_path: Path) -> None:
    """The env must see the .venv the install step creates (else pytest is not on PATH)."""
    from factory.models import Commands
    from factory.runstore import RunStore
    from factory.stations.baseline import run_baseline
    from tests.e2e_helpers import make_config

    clone = _clone(tmp_path / "repo")
    py = PY.replace("\\", "/")  # shlex.split would eat Windows backslashes
    commands = Commands(runner="generic", install=[f"{py} -c \"import os; os.makedirs('.venv')\""],
                        test=f"{py} -c \"pass\"")
    seen: list[bool] = []

    def test_env() -> dict[str, str]:
        seen.append((clone / ".venv").is_dir())
        return scrubbed_env(tmp_path / "home", workdir=clone)

    store = RunStore.create(tmp_path / "home", "b")
    run_baseline(store, make_config(tmp_path), repo=clone, commands=commands,
                 install_env=scrubbed_env(tmp_path / "home"), test_env=test_env)
    assert seen == [True]
