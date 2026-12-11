"""Integrate station and factory git safety (SPEC §12, §11.1, §5.3 resume).

- the squash merge is idempotent: a second merge of the same task returns the
  existing commit; a half-done squash is discarded and redone;
- a source-repo commit with the same subject never counts as "already merged";
- the target repo's git hooks never run for factory git commands;
- a failed ``git add``/``git commit`` raises instead of letting the gate check a
  stale HEAD.
"""

import os
import stat
from pathlib import Path

import pytest

from factory.gates.integrity import GitError
from factory.gates.task_gate import commit_worktree
from factory.models import Task
from factory.stations.integrate import find_merge_commit, merge_task

from tests.gitfix import git, head, init_repo, write

ENV = dict(os.environ)
TASK = Task(id="T1", title="Add b", kind="feature", description="Add b.txt.", check="test")


def _repo_with_task_branch(path: Path) -> str:
    """``main`` with one file; branch ``task`` adds b.txt. Returns main's sha."""
    base = init_repo(path, {"a.txt": "a\n"})
    git(path, "checkout", "-q", "-b", "task")
    write(path, {"b.txt": "b\n"})
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "builder(T1): Add b [run 1]")
    git(path, "checkout", "-q", "main")
    return base


def _subjects(repo: Path, base: str) -> list[str]:
    return git(repo, "log", "--format=%s", f"{base}..HEAD").stdout.splitlines()


def _failing_hooks(path: Path, marker: Path) -> Path:
    """A hooks dir whose every hook writes ``marker`` and fails; set as core.hooksPath."""
    hooks = path / "hooks"
    hooks.mkdir()
    for name in ("pre-commit", "commit-msg", "post-commit", "post-checkout", "pre-merge-commit"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\necho ran >> {marker}\nexit 1\n", encoding="utf-8")
        hook.chmod(hook.stat().st_mode | stat.S_IEXEC)
    return hooks


def test_merge_is_one_commit_and_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _repo_with_task_branch(repo)

    sha = merge_task(repo, TASK, "task", ENV)
    assert _subjects(repo, base) == ["T1: Add b"]
    # Resume after a kill between the commit and the state save: no second merge.
    assert merge_task(repo, TASK, "task", ENV) == sha
    assert _subjects(repo, base) == ["T1: Add b"]


def test_half_done_squash_is_discarded_and_redone(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _repo_with_task_branch(repo)
    git(repo, "merge", "--squash", "task")  # killed before the commit
    write(repo, {"leftover.pyc": "x"})  # untracked build output in repo/

    merge_task(repo, TASK, "task", ENV)
    assert _subjects(repo, base) == ["T1: Add b"]
    assert git(repo, "status", "--porcelain").stdout == ""


def test_source_history_commit_is_not_mistaken_for_this_run(tmp_path: Path) -> None:
    # The source repo already contains a factory commit "T1: Add b" (an earlier run merged upstream).
    source = tmp_path / "source"
    init_repo(source, {"a.txt": "a\n"})
    write(source, {"old.txt": "old\n"})
    git(source, "add", "-A")
    git(source, "-c", "user.name=factory", "-c", "user.email=factory@local", "commit", "-q", "-m", "T1: Add b")

    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--local", str(source), str(clone))
    assert find_merge_commit(clone, "T1: Add b", ENV) is None


def test_repo_hooks_never_run_for_factory_git(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _repo_with_task_branch(repo)
    marker = tmp_path / "hook-ran"
    git(repo, "config", "core.hooksPath", str(_failing_hooks(tmp_path, marker)))  # e.g. husky

    git(repo, "checkout", "-q", "task")  # test helper git: hooks would run here, so reset the marker
    git(repo, "checkout", "-q", "main")
    marker.unlink(missing_ok=True)

    sha = merge_task(repo, TASK, "task", ENV)
    assert sha == head(repo)
    write(repo, {"c.txt": "c\n"})
    assert commit_worktree(repo, "builder(T2): Add c [run 1]", ENV) == head(repo)
    assert _subjects(repo, base) == ["builder(T2): Add c [run 1]", "T1: Add b"]
    assert not marker.exists()


def test_commit_failure_raises_instead_of_gating_a_stale_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo, {"a.txt": "a\n"})
    write(repo, {"b.txt": "b\n"})
    (repo / ".git" / "index.lock").write_text("", encoding="utf-8")  # another git holds the index

    with pytest.raises(GitError):
        commit_worktree(repo, "builder(T1): x [run 1]", ENV)
