"""Work is never lost while it is not in git (SPEC §12, §13, §23.16).

- a checkpoint commit after every file the Builder writes (registry hook),
- a resumed task continues on its branch (leftover files committed first),
- a failed task keeps its branch,
- the next builder run is told which files are already saved,
- local mode hands the run branch back to the source repo.
"""

import json
from pathlib import Path

import pytest

from factory.events import read_events
from factory.llm.client import LLMClient, ToolCall
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore
from factory.stations.builder import (
    _has_changes,
    checkpoint,
    open_task_worktree,
    progress_note,
)
from factory.tools.registry import Registry
from factory.vcs.local import LocalVCS

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.gitfix import git, head, init_repo
from tests.test_resume import _kill_after_first_builder_run, _start
from tests.test_tools import ctx_for

ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"}
BRANCH = "factory/run-T1"


def _repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    base = init_repo(repo, {"README.md": "hi\n"})
    return repo, base


def _log(path: Path, ref: str = "HEAD") -> list[str]:
    return git(path, "log", "--format=%s", ref).stdout.splitlines()


# --- registry hook -----------------------------------------------------------


def _call(name: str, args: dict[str, object]) -> ToolCall:
    return ToolCall("c1", name, json.dumps(args))


def test_after_write_runs_after_write_and_edit_only(tmp_path: Path) -> None:
    notes: list[str] = []
    ctx = ctx_for("builder", tmp_path)
    ctx.after_write = notes.append
    reg = Registry()
    reg.execute(_call("write_file", {"path": "a.py", "content": "x = 1\n"}), ctx)
    reg.execute(_call("read_file", {"path": "a.py"}), ctx)
    reg.execute(_call("edit_file", {"path": "a.py", "search": "x = 1", "replace": "x = 2"}), ctx)
    assert notes == ["write_file a.py", "edit_file a.py"]


def test_after_write_not_run_for_a_denied_write(tmp_path: Path) -> None:
    notes: list[str] = []
    ctx = ctx_for("builder", tmp_path)
    ctx.after_write = notes.append
    out = Registry().execute(_call("write_file", {"path": "../escape.py", "content": "x"}), ctx)
    assert out.denied and notes == []


def test_a_failing_hook_never_fails_the_write(tmp_path: Path) -> None:
    class Sink:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        def emit(self, type: str, **fields: object) -> None:
            self.events.append((type, fields))

    def boom(note: str) -> None:
        raise RuntimeError("disk full")

    sink = Sink()
    ctx = ctx_for("builder", tmp_path)
    ctx.after_write, ctx.events = boom, sink
    out = Registry().execute(_call("write_file", {"path": "a.py", "content": "x"}), ctx)
    assert out.content.startswith("wrote a.py") and (tmp_path / "a.py").exists()
    assert any(t == "error" and f["detail"]["reason"] == "checkpoint failed" for t, f in sink.events)


# --- worktree: fresh, continue, salvage --------------------------------------


def test_fresh_worktree_branches_off_head(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    wt, got_base, continued = open_task_worktree(repo, tmp_path / "wt" / "T1", BRANCH, ENV, task_id="T1")
    assert (got_base, continued) == (base, False)
    assert (wt / "README.md").exists()


def test_checkpoint_commits_each_file_and_counts_as_a_change(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    wt, base, _ = open_task_worktree(repo, tmp_path / "wt" / "T1", BRANCH, ENV, task_id="T1")
    assert not _has_changes(wt, base, ENV)
    (wt / "app").mkdir()
    (wt / "app" / "models.py").write_text("a\nb\n")
    assert checkpoint(wt, "T1", "write_file app/models.py", ENV)
    assert checkpoint(wt, "T1", "nothing new", ENV) is None  # nothing to commit
    assert git(wt, "status", "--porcelain").stdout == ""
    assert _has_changes(wt, base, ENV)  # committed work still counts
    assert _log(wt)[0] == "checkpoint(T1): write_file app/models.py"


def test_resume_reuses_a_leftover_worktree_and_commits_its_files(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    path = tmp_path / "wt" / "T1"
    wt, _, _ = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    (wt / "saved.py").write_text("saved\n")
    checkpoint(wt, "T1", "write_file saved.py", ENV)
    (wt / "unsaved.py").write_text("killed before its checkpoint\n")  # a kill mid-write

    wt2, base2, continued = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    assert (wt2, base2, continued) == (path, base, True)
    assert (wt2 / "saved.py").exists() and (wt2 / "unsaved.py").exists()
    assert git(wt2, "status", "--porcelain").stdout == ""
    assert _log(wt2)[0] == "checkpoint(T1): saved on resume"


def test_resume_re_adds_a_missing_worktree_from_the_branch(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    path = tmp_path / "wt" / "T1"
    wt, _, _ = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    (wt / "database.py").write_text("db\n")
    checkpoint(wt, "T1", "write_file database.py", ENV)
    git(repo, "worktree", "remove", "--force", str(path))
    assert not path.exists()

    wt2, base2, continued = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    assert continued and base2 == base
    assert (wt2 / "database.py").read_text() == "db\n"


def test_a_stray_folder_is_set_aside_not_deleted(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    path = tmp_path / "wt" / "T1"
    path.mkdir(parents=True)
    (path / "precious.txt").write_text("keep me")
    open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    aside = tmp_path / "wt" / "T1.stale-1"
    assert (aside / "precious.txt").read_text() == "keep me"
    assert (path / "README.md").exists()


def test_progress_note_lists_saved_files(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    wt, base, _ = open_task_worktree(repo, tmp_path / "wt" / "T1", BRANCH, ENV, task_id="T1")
    assert progress_note(wt, base, ENV) == ""
    (wt / "app").mkdir()
    (wt / "app" / "schemas.py").write_text("a\nb\nc\n")
    (wt / "README.md").write_text("changed\n")
    checkpoint(wt, "T1", "work", ENV)
    note = progress_note(wt, base, ENV)
    assert "Do not write these files again" in note
    assert "- added app/schemas.py (3 lines)" in note
    assert "- changed README.md (1 lines)" in note


# --- LocalVCS hand-back ------------------------------------------------------


def _clone_with_run_branch(tmp_path: Path) -> tuple[Path, Path, LocalVCS]:
    source = tmp_path / "source"
    init_repo(source, {"README.md": "hi\n"})
    vcs = LocalVCS("r1", tmp_path / "clone", ENV, source=str(source))
    clone = vcs.setup(str(source))
    (clone / "app.py").write_text("print('hi')\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "T1: add app")
    return source, clone, vcs


def test_push_hands_the_run_branch_back_without_touching_the_checkout(tmp_path: Path) -> None:
    source, clone, vcs = _clone_with_run_branch(tmp_path)
    before = head(source)
    vcs.push(vcs.run_branch)
    assert git(source, "rev-parse", "factory/r1").stdout.strip() == head(clone)
    assert head(source) == before  # the checked-out branch did not move
    assert git(source, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert not (source / "app.py").exists()  # working files untouched
    assert "diff HEAD...factory/r1" in vcs.location(vcs.run_branch)


def test_push_follows_new_commits(tmp_path: Path) -> None:
    source, clone, vcs = _clone_with_run_branch(tmp_path)
    vcs.push(vcs.run_branch)
    (clone / "b.py").write_text("b\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "T2: add b")
    vcs.push(vcs.run_branch)
    assert git(source, "rev-parse", "factory/r1").stdout.strip() == head(clone)


def test_push_refusal_is_logged_not_raised(tmp_path: Path) -> None:
    source, clone, vcs = _clone_with_run_branch(tmp_path)
    vcs.push(vcs.run_branch)
    git(source, "checkout", "-q", "factory/r1")  # the person is looking at it
    (clone / "c.py").write_text("c\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "T3")
    events: list[dict] = []

    class Sink:
        def emit(self, type: str, **fields: object) -> None:
            events.append(fields["detail"])  # type: ignore[arg-type]

    vcs.events = Sink()  # type: ignore[assignment]
    vcs.push(vcs.run_branch)  # git refuses to update a checked-out branch
    assert events[-1]["ok"] is False and events[-1]["message"]


# --- through the orchestrator --------------------------------------------------


def test_full_run_hands_code_back_and_keeps_checkpoints(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    config = make_config(tmp_path)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        assert orch.run() == "done"
    store = RunStore.open(config.home_path(), orch.store.run_id)
    branch = f"factory/{store.run_id}"
    assert git(source, "rev-parse", branch).stdout.strip() == head(store.repo_dir)
    assert "def subtract" in git(source, "show", f"{branch}:calc.py").stdout
    assert git(source, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    task_log = _log(store.repo_dir, f"{branch}-T1")
    assert "checkpoint(T1): edit_file calc.py" in task_log
    assert f"- code: branch {branch} in {source.resolve()}" in store.summary_md.read_text()


def test_resumed_task_continues_on_its_branch_and_is_told_what_exists(tmp_path: Path) -> None:
    config, source, ticket, base = _start(tmp_path)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        _kill_after_first_builder_run(orch)
        with pytest.raises(KeyboardInterrupt):
            orch.run()

    store = RunStore.open(config.home_path(), run_id)
    task_branch = f"factory/{run_id}-T1"
    saved = git(store.repo_dir, "rev-parse", task_branch).stdout.strip()
    assert "def subtract" in git(store.repo_dir, "show", f"{saved}:calc.py").stdout  # in git before resume

    with LLMClient(config) as client:
        assert Orchestrator.resume(config, client, run_id, skip_doctor=True).run() == "done"

    # The branch was continued, not recreated: run 1's checkpoint is still its ancestor.
    assert git(store.repo_dir, "merge-base", "--is-ancestor", saved, task_branch).returncode == 0
    run2 = store.transcript("builder", "T1", 2).read_text()
    assert "interrupted earlier and is continuing" in run2
    assert "changed calc.py" in run2


def test_failed_task_keeps_its_branch(tmp_path: Path) -> None:
    config, source, ticket, _ = _start(tmp_path, limits={"task_max_builder_runs": 1})
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        _kill_after_first_builder_run(orch)
        with pytest.raises(KeyboardInterrupt):
            orch.run()
    with LLMClient(config) as client:
        # T1 failed, so AC-1's hidden test fails and no fix task appears: fail closed (§23.21).
        assert Orchestrator.resume(config, client, run_id, skip_doctor=True).run() == "failed"

    store = RunStore.open(config.home_path(), run_id)
    t1 = store.load_state().tasks[0]
    assert t1.status == "failed" and t1.branch == f"factory/{run_id}-T1"
    assert "def subtract" in git(store.repo_dir, "show", f"{t1.branch}:calc.py").stdout
    assert not store.task_worktree("T1").exists()
    assert "work is kept on branch" in store.decisions_md.read_text()
    checkpoints = [e for e in read_events(store.events_jsonl)
                   if e.type == "commit" and e.detail.get("checkpoint")]
    assert checkpoints


# --- §23.56 a saved branch behind the run branch catches up ------------------


def _advance_run_branch(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"merge {name}")


def test_resumed_branch_behind_run_branch_gets_its_code(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    path = tmp_path / "wt" / "T1"
    wt, _, _ = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    (wt / "dashboard.ts").write_text("task work\n")
    checkpoint(wt, "T1", "write_file dashboard.ts", ENV)
    git(repo, "worktree", "remove", "--force", str(path))
    _advance_run_branch(repo, "seeder.ts", "merged by a later task\n")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()

    wt2, base2, continued = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    assert continued and base2 == head  # the review diff is the task's own change only
    assert (wt2 / "seeder.ts").exists() and (wt2 / "dashboard.ts").read_text() == "task work\n"


def test_conflicting_branch_is_set_aside_and_task_starts_fresh(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    path = tmp_path / "wt" / "T1"
    wt, _, _ = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    (wt / "shared.ts").write_text("task version\n")
    checkpoint(wt, "T1", "write_file shared.ts", ENV)
    git(repo, "worktree", "remove", "--force", str(path))
    _advance_run_branch(repo, "shared.ts", "run branch version\n")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()

    wt2, base2, continued = open_task_worktree(repo, path, BRANCH, ENV, task_id="T1")
    assert (continued, base2) == (False, head)
    assert (wt2 / "shared.ts").read_text() == "run branch version\n"
    kept = git(repo, "show", f"{BRANCH}-stale-1:shared.ts").stdout
    assert kept == "task version\n"
