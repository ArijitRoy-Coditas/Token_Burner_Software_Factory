"""Integrate station (SPEC §5.1 station 7, §12, FR-19).

Squash-merges one approved task branch into the run branch in ``repo/`` and makes
exactly **one commit per completed task** (AC-14.3). With ``max_parallel_agents:
1`` every task branch is created from the current run-branch HEAD, so the
post-merge gate is skipped (§12). Parallel-mode merge conflicts and the
``merge_fix`` task are M11. Agents never call git — this is factory code.

The merge is idempotent so ``--resume`` works after a kill at any point (§5.3):
if the run branch already has this task's factory commit (killed after the commit,
before ``state.json`` said ``merged``) that commit is returned; a half-done squash
(killed after ``merge --squash``, before the commit) is discarded and redone.
Before squashing, ``repo/`` is returned to a clean HEAD (``_discard_partial_merge``).
"""

from collections.abc import Mapping
from pathlib import Path

from factory.events import EventWriter
from factory.gates.integrity import run_git, run_git_checked
from factory.gates.task_gate import GIT_USER
from factory.install import unlink_dependency_dirs
from factory.models import Task

FACTORY_EMAIL = "factory@local"  # the author of every factory commit (GIT_USER)


class MergeError(Exception):
    """A squash merge could not be completed (e.g. an unexpected conflict)."""


def merge_message(task: Task) -> str:
    return f"{task.id}: {task.title}"


def merge_task(
    repo: Path,
    task: Task,
    branch: str,
    env: Mapping[str, str],
    *,
    worktree: Path | None = None,
    events: EventWriter | None = None,
) -> str:
    """Squash-merge ``branch`` into the run branch and commit ``<id>: <title>``.
    Returns the run-branch commit sha for the task (an existing one if the task was
    already merged). Removes the task worktree (branch kept)."""
    message = merge_message(task)
    sha = find_merge_commit(repo, message, env)
    if sha is None:
        sha = _squash_and_commit(repo, branch, message, env)
        if events is not None:
            events.emit("merge", task=task.id, detail={"branch": branch, "commit": sha, "message": message})
    elif events is not None:
        events.emit("merge", task=task.id, detail={
            "branch": branch, "commit": sha, "message": message, "already_merged": True,
        })
    _remove_worktree(repo, worktree, env)
    return sha


def find_merge_commit(repo: Path, message: str, env: Mapping[str, str]) -> str | None:
    """The factory's squash commit with exactly ``message`` made in *this* run, if
    any. History of the source repo (every ``origin/*`` ref of the clone) is
    excluded, so an earlier run's commit merged upstream never matches."""
    proc = run_git_checked(
        repo, ["log", "--format=%H%x09%s", f"--author={FACTORY_EMAIL}", "HEAD", "--not", "--remotes"], env,
    )
    for line in proc.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        if subject == message:
            return sha
    return None


def _squash_and_commit(repo: Path, branch: str, message: str, env: Mapping[str, str]) -> str:
    _discard_partial_merge(repo, env)
    merge = run_git(repo, ["merge", "--squash", branch], env)
    if merge.returncode != 0:
        _discard_partial_merge(repo, env)
        raise MergeError(f"squash merge of {branch} failed: {merge.stdout}\n{merge.stderr}".strip())

    staged = run_git(repo, ["diff", "--cached", "--quiet"], env)
    if staged.returncode == 0:
        raise MergeError(f"{branch} produced no changes to merge")

    commit = run_git(repo, [*GIT_USER, "commit", "--no-verify", "-q", "-m", message], env)
    if commit.returncode != 0:
        _discard_partial_merge(repo, env)
        raise MergeError(f"commit of {branch} failed: {commit.stdout}\n{commit.stderr}".strip())
    return run_git_checked(repo, ["rev-parse", "HEAD"], env).stdout.strip()


def _discard_partial_merge(repo: Path, env: Mapping[str, str]) -> None:
    """Return ``repo/`` to a clean HEAD before (or after a failed) squash merge.

    Only factory code writes to ``repo/``, so this drops just a half-done squash
    (killed before its commit) and leftovers of the baseline's build/test run: tracked
    files reset to HEAD, untracked *non-ignored* files removed (they would block a
    merge that adds the same path, e.g. ``__pycache__/`` when the repo has no
    .gitignore). Ignored paths — ``node_modules``, ``.venv``, ``.factory/`` — stay."""
    dirty = run_git(repo, ["status", "--porcelain", "--untracked-files=no"], env)
    if dirty.stdout.strip():
        run_git_checked(repo, ["reset", "-q", "--hard", "HEAD"], env)
    run_git_checked(repo, ["clean", "-q", "-f", "-d"], env)


def _remove_worktree(repo: Path, worktree: Path | None, env: Mapping[str, str]) -> None:
    if worktree is not None and worktree.exists():
        unlink_dependency_dirs(worktree)
        run_git(repo, ["worktree", "remove", "--force", str(worktree)], env)
        run_git(repo, ["worktree", "prune"], env)
