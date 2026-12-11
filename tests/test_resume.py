"""Resume (SPEC §21, §5.3): stop before building, or kill mid-build or right
after a merge commit, then resume to completion without redoing finished
stations, without spending a task's builder runs twice and without merging twice."""

from pathlib import Path

import pytest

from factory.events import read_events
from factory.llm.client import LLMClient
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore
from factory.stations import integrate as integrate_station

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.gitfix import git


def _role_calls(store: RunStore) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in read_events(store.events_jsonl):
        if event.type == "model_call" and event.role:
            counts[event.role] = counts.get(event.role, 0) + 1
    return counts


def test_stop_before_building_then_resume_completes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    config = make_config(tmp_path)

    # Run 1: stop the moment we reach the building phase (mapper/analyst/planner done).
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        orch._stop_requested = lambda: orch.state.phase == "building"  # type: ignore[method-assign]
        outcome1 = orch.run()

    assert outcome1 == "stopped"
    store = RunStore.open(config.home_path(), run_id)
    state1 = store.load_state()
    assert state1.phase == "building"
    assert all(t.status == "pending" for t in state1.tasks)
    assert not store.summary_md.exists()

    before = _role_calls(store)
    assert before.get("mapper") == 1
    assert before.get("analyst") == 1
    assert before.get("planner") == 1
    assert before.get("builder", 0) == 0

    # Run 2: resume. Finishes the build without re-running the earlier stations.
    with LLMClient(config) as client:
        orch2 = Orchestrator.resume(config, client, run_id, skip_doctor=True)
        outcome2 = orch2.run()

    assert outcome2 == "done"
    state2 = store.load_state()
    assert [t.status for t in state2.tasks] == ["merged"]
    assert state2.commits == 1
    assert store.summary_md.exists()

    after = _role_calls(store)
    # Finished stations were not redone; only the builder ran on resume.
    assert after.get("mapper") == 1
    assert after.get("analyst") == 1
    assert after.get("planner") == 1
    assert after.get("builder", 0) >= 1


# --- kill mid-build (SPEC §21: "kill after builder step") -------------------


def _start(tmp_path: Path, limits: dict[str, int] | None = None):
    source = tmp_path / "source"
    base = make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    config = make_config(tmp_path, limits=limits)
    return config, source, ticket, base


def _kill_after_first_builder_run(orch: Orchestrator) -> None:
    """Simulate a kill right after the first builder run is saved to state.json
    (before its gate). KeyboardInterrupt is not caught by the orchestrator, like a
    real kill, so the run stays resumable."""
    real_save = orch._save

    def save_then_kill() -> None:
        real_save()
        if any(t.status == "running" and t.builder_runs >= 1 for t in orch.state.tasks):
            raise KeyboardInterrupt("simulated kill after a builder step")

    orch._save = save_then_kill  # type: ignore[method-assign]


def test_kill_after_builder_step_then_resume_keeps_counts(tmp_path: Path) -> None:
    config, source, ticket, base = _start(tmp_path)

    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        _kill_after_first_builder_run(orch)
        with pytest.raises(KeyboardInterrupt):
            orch.run()

    store = RunStore.open(config.home_path(), run_id)
    killed = store.load_state()
    assert killed.phase == "building"
    assert (killed.tasks[0].status, killed.tasks[0].builder_runs) == ("running", 1)
    tokens_before = killed.tokens.in_ + killed.tokens.out
    assert tokens_before > 0
    assert store.transcript("builder", "T1", 1).exists()
    first_transcript = store.transcript("builder", "T1", 1).read_text()

    with LLMClient(config) as client:
        orch2 = Orchestrator.resume(config, client, run_id, skip_doctor=True)
        # B5: tokens spent before the kill still count against run_max_tokens.
        assert orch2.budget.tokens == tokens_before
        assert orch2.run() == "done"

    state = store.load_state()
    t1 = state.tasks[0]
    # B5: the resumed task continues counting builder runs (1 before the kill + 1 now).
    assert (t1.status, t1.builder_runs) == ("merged", 2)
    assert state.tokens.in_ + state.tokens.out > tokens_before
    # Run numbering continued: run 1's transcript is untouched, run 2 has its own files.
    assert store.transcript("builder", "T1", 1).read_text() == first_transcript
    assert store.transcript("builder", "T1", 2).exists()
    assert store.task_gate_json("T1", 2).exists()

    calls = _role_calls(store)
    assert (calls["mapper"], calls["analyst"], calls["planner"]) == (1, 1, 1)
    assert git(store.repo_dir, "log", "--format=%s", f"{base}..HEAD").stdout.splitlines() == [
        "T1: Add subtract function"
    ]


def test_resume_never_exceeds_task_max_builder_runs(tmp_path: Path) -> None:
    config, source, ticket, _ = _start(tmp_path, limits={"task_max_builder_runs": 1})

    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        _kill_after_first_builder_run(orch)
        with pytest.raises(KeyboardInterrupt):
            orch.run()

    store = RunStore.open(config.home_path(), run_id)
    builder_calls = _role_calls(store)["builder"]

    with LLMClient(config) as client:
        # T1 failed, so AC-1's hidden test fails and no fix task appears: fail closed (§23.21).
        assert Orchestrator.resume(config, client, run_id, skip_doctor=True).run() == "failed"

    # The one allowed run was spent before the kill: no new builder run on resume.
    t1 = store.load_state().tasks[0]
    assert (t1.status, t1.builder_runs) == ("failed", 1)
    assert _role_calls(store)["builder"] == builder_calls


# --- kill between the merge commit and the state save (B2) -----------------


def test_kill_after_merge_commit_then_resume_does_not_merge_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, source, ticket, base = _start(tmp_path)
    real_merge = integrate_station.merge_task

    def merge_then_kill(*args, **kwargs):
        real_merge(*args, **kwargs)
        raise KeyboardInterrupt("simulated kill after the merge commit")

    monkeypatch.setattr(integrate_station, "merge_task", merge_then_kill)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        with pytest.raises(KeyboardInterrupt):
            orch.run()
    monkeypatch.undo()

    store = RunStore.open(config.home_path(), run_id)
    killed = store.load_state()
    assert killed.tasks[0].status == "approved"  # merged in git, not yet in state
    merged_sha = git(store.repo_dir, "rev-parse", "HEAD").stdout.strip()

    with LLMClient(config) as client:
        assert Orchestrator.resume(config, client, run_id, skip_doctor=True).run() == "done"

    state = store.load_state()
    assert state.tasks[0].status == "merged"
    assert state.tasks[0].commit == merged_sha
    assert state.commits == 1
    assert git(store.repo_dir, "log", "--format=%s", f"{base}..HEAD").stdout.splitlines() == [
        "T1: Add subtract function"
    ]
    merges = [e for e in read_events(store.events_jsonl) if e.type == "merge"]
    assert merges[-1].detail.get("already_merged") is True
