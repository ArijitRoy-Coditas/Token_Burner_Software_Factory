"""The Result page (SPEC §15, §23.34): what a finished run delivered, and a way to
see it without git.

- **Where it is**: the run branch ``factory/<run_id>`` in the run clone and, after
  the local "push", in the source repo; the PR link when there is a real one;
  copyable checkout and diff commands.
- **What changed**: ``git diff --numstat`` of the run's own commits (those not
  reachable from the source repo's ``origin/*``), and a viewer for one changed
  file (its diff and its content at the branch head). Only changed files can be
  read, and only through ``git show`` of the branch: never the working disk.
- **Download**: ``git archive --format=zip`` of the branch head.
- **Run it**: start the delivered app in a throwaway ``preview`` worktree with the
  start command QA used (from its recorded evidence) or ``commands.json.start``,
  under the same rules as the QA agent's ``start_app`` (§11.8): allowed
  launchers, no absolute or ``..`` paths, the danger check, ``shlex.split``,
  the scrubbed env, a free loopback port, its own process group. One preview per
  run; stopped on request and when the dashboard exits.

Everything here is read-only on the run except the preview worktree.
"""

import json
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.gates.integrity import run_git
from factory.models import BugBook, Commands, QAReport
from factory.runstore import RunStore, read_model_or_none
from factory.sandbox.env import scrubbed_env
from factory.tools.qa import QASession, QAToolError

FILES_MAX = 300
VIEW_MAX_BYTES = 200_000
ZIP_TIMEOUT_S = 60
_SAFE_PATH = re.compile(r"^[^\x00]+$")


class ResultError(ValueError):
    """Shown to the person as the error text (HTTP 400/404)."""


@dataclass
class Preview:
    run_id: str
    session: QASession
    worktree: Path
    command: str
    started_at: float = field(default_factory=time.time)


def branch_name(store: RunStore) -> str:
    return f"factory/{store.run_id}"


def _env(store: RunStore) -> dict[str, str]:
    return scrubbed_env(store.sandbox_home)


def _git(store: RunStore, args: list[str]) -> subprocess.CompletedProcess[str]:
    return run_git(store.repo_dir, ["-c", "core.fsmonitor=false", *args], _env(store))


def base_commit(store: RunStore) -> str | None:
    """The commit the run started from: the parent of its first own commit."""
    if not Path(store.repo_dir).is_dir() or _git(store, ["rev-parse", "--verify", "-q", branch_name(store)]).returncode:
        return None
    own = _git(store, ["rev-list", "--reverse", branch_name(store), "--not", "--remotes=origin"])
    first = own.stdout.split()[0] if own.returncode == 0 and own.stdout.split() else None
    if first is None:
        return None
    parent = _git(store, ["rev-parse", "--verify", "-q", f"{first}^"])
    return parent.stdout.strip() if parent.returncode == 0 else None


def changed_files(store: RunStore) -> list[dict[str, Any]]:
    base = base_commit(store)
    if base is None:
        return []
    stat = _git(store, ["diff", "--numstat", "--no-renames", base, branch_name(store), "--"])
    names = _git(store, ["diff", "--name-status", "--no-renames", base, branch_name(store), "--"])
    kinds = {}
    for line in names.stdout.splitlines():
        kind, _, path = line.partition("\t")
        kinds[path] = {"A": "added", "D": "deleted", "M": "modified"}.get(kind[:1], "changed")
    files = []
    for line in stat.stdout.splitlines()[:FILES_MAX]:
        added, removed, path = (line.split("\t", 2) + ["", "", ""])[:3]
        files.append({"path": path, "status": kinds.get(path, "changed"),
                      "added": int(added) if added.isdigit() else None,
                      "removed": int(removed) if removed.isdigit() else None})
    return files


def _pr_url(store: RunStore, state: Any) -> str | None:
    if getattr(state, "pr_url", None):
        return state.pr_url
    summary = Path(store.summary_md)
    if summary.is_file():
        for line in summary.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("- PR: "):
                value = line[len("- PR: "):].strip()
                return value if value.startswith(("http://", "https://", "local://")) else None
    return None


def _source(store: RunStore) -> str | None:
    inputs = Path(store.run_dir) / "inputs.json"
    try:
        source = json.loads(inputs.read_text(encoding="utf-8")).get("repo_source") if inputs.is_file() else None
    except (OSError, ValueError):
        return None
    return source if isinstance(source, str) and source else None


def start_command(store: RunStore) -> tuple[str | None, bool]:
    """(command, proposed): the command QA started the app with, else commands.json start.
    ``proposed`` means it came from a model and gets the stricter launcher rules."""
    for path in sorted((Path(store.run_dir) / "qa").glob("qa-*.json"), reverse=True,
                       key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 0):
        report = read_model_or_none(path, QAReport)
        if report is None:
            continue
        started = [e for e in report.evidence if e.action == "start_app" and e.output.startswith("app started")]
        if started:
            return started[-1].request, True
    commands = read_model_or_none(Path(store.commands_json), Commands)
    return (commands.start, False) if commands and commands.start else (None, False)


def summary(store: RunStore, previews: Mapping[str, Preview]) -> dict[str, Any]:
    state = store.load_state()
    branch = branch_name(store)
    source = _source(store)
    in_source = bool(source and Path(source).is_dir()
                     and run_git(Path(source), ["-c", "core.fsmonitor=false", "rev-parse", "--verify", "-q", branch],
                                 _env(store)).returncode == 0)
    where = source if in_source else str(store.repo_dir)
    command, _ = start_command(store)
    latest_qa = sorted((Path(store.run_dir) / "qa").glob("qa-*.json"))
    qa = read_model_or_none(latest_qa[-1], QAReport) if latest_qa else None
    book = read_model_or_none(Path(store.run_dir) / "bugs.json", BugBook) or BugBook()
    preview = previews.get(store.run_id)
    running = preview is not None and preview.session.running
    return {
        "run_id": store.run_id, "phase": state.phase, "branch": branch, "repo": where,
        "in_source_repo": in_source, "pr_url": _pr_url(store, state),
        "commands": {"checkout": f"git -C {where} checkout {branch}",
                     "diff": f"git -C {where} diff {base_commit(store) or 'HEAD'}...{branch}"},
        "files": changed_files(store), "start_command": command,
        "tests": state.tests.model_dump(), "hidden": state.hidden.model_dump(),
        "qa": None if qa is None else {"status": qa.status, "passed": sum(r.verdict == "pass" for r in qa.results),
                                       "total": len(qa.results)},
        "bugs": {"total": len(book.bugs), "open": sum(b.status not in ("retest_passed", "not_a_bug", "wont_fix")
                                                     for b in book.bugs)},
        "preview": {"running": running, "url": preview.session.base_url if running else None,
                    "command": preview.command if preview else None},
    }


def file_view(store: RunStore, path: str) -> dict[str, Any]:
    """One changed file: its diff against the run's start and its content at the head."""
    if not _SAFE_PATH.match(path) or path not in {f["path"] for f in changed_files(store)}:
        raise ResultError("not a file this run changed")
    base, branch = base_commit(store), branch_name(store)
    diff = _git(store, ["diff", "--no-color", "--no-renames", base or "HEAD", branch, "--", path])
    shown = _git(store, ["show", f"{branch}:{path}"])
    content = shown.stdout if shown.returncode == 0 else ""
    return {"path": path, "diff": diff.stdout[:VIEW_MAX_BYTES], "content": content[:VIEW_MAX_BYTES],
            "truncated": len(diff.stdout) > VIEW_MAX_BYTES or len(content) > VIEW_MAX_BYTES,
            "deleted": shown.returncode != 0}


def archive(store: RunStore) -> bytes:
    """A zip of the branch head (``git archive``), folder named after the run."""
    if base_commit(store) is None:
        raise ResultError("this run has no delivered code yet")
    proc = subprocess.run(
        ["git", "-C", str(store.repo_dir), "-c", "core.fsmonitor=false", "archive", "--format=zip",
         f"--prefix={store.run_id}/", branch_name(store)],
        env=_env(store), capture_output=True, timeout=ZIP_TIMEOUT_S, check=False,
    )
    if proc.returncode != 0:
        raise ResultError("git archive failed: " + proc.stderr.decode("utf-8", "replace")[-300:])
    return proc.stdout


def start_preview(store: RunStore, previews: dict[str, Preview]) -> dict[str, Any]:
    """Start the delivered app from a fresh ``preview`` worktree at the branch head."""
    command, proposed = start_command(store)
    if not command:
        raise ResultError("no start command is known for this result: it may be a library (see the code and "
                          "QA's function calls), or QA never started an app")
    if base_commit(store) is None:
        raise ResultError("this run has no delivered code yet")
    stop_preview(store.run_id, previews)
    from factory.stations.baseline import link_worktree_deps

    worktree = Path(store.workspace_dir) / "preview"
    env = _env(store)
    _git(store, ["worktree", "remove", "--force", str(worktree)])
    _git(store, ["worktree", "prune"])
    added = _git(store, ["worktree", "add", "--detach", str(worktree), branch_name(store)])
    if added.returncode != 0:
        raise ResultError("could not check out the result: " + added.stderr[-300:])
    link_worktree_deps(Path(store.repo_dir), worktree)
    session = QASession(workdir=worktree, env=scrubbed_env(store.sandbox_home, workdir=worktree),
                        configured_start=None if proposed else command, start_timeout_s=30.0)
    try:
        session.start(command if proposed else None)
    except QAToolError as exc:
        session.stop()
        raise ResultError(str(exc)) from exc
    previews[store.run_id] = Preview(run_id=store.run_id, session=session, worktree=worktree, command=command)
    return {"running": True, "url": session.base_url, "command": command}


def stop_preview(run_id: str, previews: dict[str, Preview]) -> bool:
    preview = previews.pop(run_id, None)
    if preview is None:
        return False
    preview.session.stop()
    return True


def stop_all(previews: dict[str, Preview]) -> None:
    for run_id in list(previews):
        stop_preview(run_id, previews)
