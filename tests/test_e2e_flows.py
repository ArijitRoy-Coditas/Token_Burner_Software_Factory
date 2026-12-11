"""End-to-end FakeLLM runs for the build-loop branches beyond the happy path
(SPEC §5.3, §12, §20): gate failure → builder retry with feedback, a task that
exhausts its runs (failed) with its dependents skipped, several tasks each
squash-merged as exactly one commit, and a station error ending the run as
``failed`` with a summary."""

import json
from pathlib import Path

from factory.events import read_events
from factory.models import GateResult

from tests.e2e_helpers import run_scenario
from tests.gitfix import git


def _subjects(repo: Path, base: str) -> list[str]:
    return git(repo, "log", "--format=%s", f"{base}..HEAD").stdout.splitlines()


def _files(repo: Path, sha: str) -> list[str]:
    return git(repo, "show", "--name-only", "--format=", sha).stdout.split()


def test_gate_failure_retries_builder_with_feedback(tmp_path: Path) -> None:
    # The wrong subtract (`a + b + 0`) and the fix (`a - b`) differ in size: Python
    # validates a .pyc only by the source's whole-second mtime and size, and FakeLLM
    # runs take milliseconds. The sandbox env now sets PYTHONDONTWRITEBYTECODE=1 so
    # the gate leaves no .pyc; the size difference keeps the test independent of that.
    outcome, store, base = run_scenario(tmp_path, "e2e_retry")
    assert outcome == "done"

    state = store.load_state()
    t1 = state.tasks[0]
    assert (t1.status, t1.builder_runs) == ("merged", 2)

    run1 = GateResult.model_validate_json(store.task_gate_json("T1", 1).read_text())
    run2 = GateResult.model_validate_json(store.task_gate_json("T1", 2).read_text())
    assert not run1.passed
    assert "test_subtract" in run1.feedback_for_builder
    assert run2.passed

    # The second builder run was told why the first was sent back.
    transcript = store.transcript("builder", "T1", 2).read_text()
    assert "You have worked on this task before" in transcript
    assert "test_subtract" in transcript
    first = store.transcript("builder", "T1", 1).read_text()
    assert "sent back" not in first

    # Both runs end up as one squash commit with the fixed code and the new test.
    repo = store.repo_dir
    assert _subjects(repo, base) == ["T1: Add subtract function"]
    assert "return a - b" in (repo / "calc.py").read_text()
    assert (repo / "test_subtract.py").exists()


def test_exhausted_task_fails_and_dependents_are_skipped(tmp_path: Path) -> None:
    outcome, store, base = run_scenario(tmp_path, "e2e_skip", limits={"task_max_builder_runs": 2})
    # T3 merged and every final check passed, but T1/T2 did not: the merged work is
    # handed over as a partial run with an honest PR, never as done (§23.28).
    assert outcome == "partial"
    stuck = store.load_state().stuck_on or ""
    assert stuck.startswith("partial:") and "required tasks were not completed" in stuck
    prs = [e.detail for e in read_events(store.events_jsonl) if e.detail.get("action") == "open_pr"]
    assert len(prs) == 1 and prs[0]["title"].startswith("factory (partial):")

    state = store.load_state()
    by_id = {t.id: t for t in state.tasks}
    assert (by_id["T1"].status, by_id["T1"].builder_runs) == ("failed", 2)
    assert (by_id["T2"].status, by_id["T2"].builder_runs) == ("skipped", 0)
    # §23.31: the state says what actually stopped each task, for the dashboard's "why" column.
    assert by_id["T1"].reason.startswith("last problem after 2 builder run(s): ")
    assert by_id["T2"].reason == "skipped: depends on T1 (failed)"
    assert by_id["T3"].reason is None
    assert by_id["T3"].status == "merged"  # the run continues with independent tasks

    # T2 never got a builder; only T1's two runs and T3's run happened.
    builder_runs = {e.task for e in read_events(store.events_jsonl)
                    if e.type == "model_call" and e.role == "builder"}
    assert "T2" not in builder_runs
    assert not store.transcript("builder", "T2", 1).exists()

    assert _subjects(store.repo_dir, base) == ["T3: Add subtract function"]
    assert state.commits == 1

    summary = store.summary_md.read_text()
    assert "task T1 failed" in summary
    assert "task T2 skipped" in summary
    assert "T1: task failed after 2 builder run(s)" in store.decisions_md.read_text()


def test_each_task_is_exactly_one_commit(tmp_path: Path) -> None:
    outcome, store, base = run_scenario(tmp_path, "e2e_multi")
    assert outcome == "done"

    state = store.load_state()
    assert [(t.id, t.status, t.builder_runs) for t in state.tasks] == [("T1", "merged", 1), ("T2", "merged", 1)]
    assert state.commits == 2

    repo = store.repo_dir
    assert _subjects(repo, base) == ["T2: Add a subtract test", "T1: Add subtract function"]
    shas = git(repo, "log", "--format=%H", f"{base}..HEAD").stdout.split()
    assert _files(repo, shas[1]) == ["calc.py"]
    assert _files(repo, shas[0]) == ["test_subtract.py"]
    # The state records each task's run-branch commit, in order.
    assert [t.commit for t in state.tasks] == [shas[1], shas[0]]
    # Worktrees are removed after merge; the task branches are kept as the trail.
    assert not store.task_worktree("T1").exists()
    assert git(repo, "rev-parse", "--verify", f"factory/{store.run_id}-T2").returncode == 0


def test_station_error_ends_run_failed_with_summary(tmp_path: Path) -> None:
    # The Mapper proposes `curl …` as lint; the danger check raises MapperError.
    outcome, store, _ = run_scenario(tmp_path, "e2e_danger")
    assert outcome == "failed"

    state = store.load_state()
    assert state.phase == "failed"
    assert "MapperError" in (state.stuck_on or "")
    assert not store.commands_json.exists()  # the dangerous commands.json was never written

    summary = store.summary_md.read_text()
    assert "Ended as failed" in summary
    assert "curl" in summary

    errors = [e for e in read_events(store.events_jsonl) if e.type == "error"]
    assert errors and "MapperError" in json.dumps(errors[-1].detail)
