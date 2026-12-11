"""Unit tests for the M4 building blocks: budgets, questions, LocalVCS, summary,
and the task-branch / spec-excerpt helpers."""

from datetime import datetime, timezone
from pathlib import Path

from factory.budgets import Budget
from factory.models import (
    Acceptance,
    AcceptanceCriterion,
    Plan,
    RunState,
    Task,
    TaskState,
)
from factory.questions import ask, open_questions, record_operator_answer
from factory.reporting.summary import append_decision, write_summary
from factory.runstore import RunStore, atomic_write_json
from factory.sandbox.env import scrubbed_env
from factory.stations.builder import spec_excerpt, task_branch
from factory.vcs.local import LocalVCS

from tests.gitfix import init_repo


# --- budgets ---------------------------------------------------------------


def test_budget_warning_and_exhaustion() -> None:
    clock = iter([0.0, 0.0, 0.0, 0.0])
    b = Budget(max_tokens=1000, max_minutes=10, clock=lambda: next(clock))
    assert b.warning() is None
    b.add_tokens(700, 100)  # 80%
    assert b.warning() and "tokens" in b.warning()
    assert not b.exhausted()
    b.add_tokens(200, 0)  # 100%
    assert b.exhausted()


def test_budget_minutes() -> None:
    now = [0.0]
    b = Budget(max_tokens=10, max_minutes=1, clock=lambda: now[0])
    now[0] = 30.0  # 30 s = 0.5 min
    assert 0.49 < b.minutes < 0.51
    assert not b.exhausted()
    now[0] = 61.0
    assert b.exhausted()


# --- questions -------------------------------------------------------------


def _store(tmp_path: Path) -> RunStore:
    store = RunStore.create(tmp_path / "home", "q")
    store.save_state(RunState(run_id=store.run_id, team="t", phase="analysing",
                              started_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
    return store


def test_question_times_out_to_default(tmp_path: Path) -> None:
    store = _store(tmp_path)
    from factory.models import Question

    q = Question(question="which?", options=["A", "B"], default="A")
    answer = ask(store, "analyst", q, timeout_minutes=0, sleep=lambda s: None)
    assert answer.answer == "A"
    assert answer.by == "timeout"
    assert not open_questions(store)  # answered (by timeout)
    assert "timed out" in store.decisions_md.read_text()


def test_question_operator_answer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    from factory.models import Question

    q = Question(question="which?", options=["A", "B"], default="A")
    record_operator_answer(store, "Q1", "B")  # answer waiting before we ask
    answer = ask(store, "analyst", q, timeout_minutes=5, sleep=lambda s: None)
    assert answer.answer == "B"
    assert answer.by == "operator"


# --- LocalVCS --------------------------------------------------------------


def test_localvcs_clone_and_noops(tmp_path: Path) -> None:
    source = tmp_path / "src"
    init_repo(source, {"a.txt": "hi\n"})
    store = RunStore.create(tmp_path / "home", "vcs")
    env = scrubbed_env(store.sandbox_home)
    vcs = LocalVCS(store.run_id, store.repo_dir, env)

    repo = vcs.setup(str(source))
    assert (repo / ".git").exists() and (repo / "a.txt").exists()
    from factory.gates.integrity import run_git
    assert run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"], env).stdout.strip() == f"factory/{store.run_id}"

    # idempotent: a second setup reuses the clone
    assert vcs.setup(str(source)) == repo
    # the source is untouched
    assert run_git(source, ["rev-parse", "--abbrev-ref", "HEAD"], env).stdout.strip() == "main"

    assert vcs.open_pr(vcs.run_branch, "t", "b").startswith("local://")
    assert vcs.wait_for_checks("x", 1).status == "no_ci"
    vcs.push(vcs.run_branch)  # no-op, no error


# --- summary ---------------------------------------------------------------


def test_write_summary(tmp_path: Path) -> None:
    store = RunStore.create(tmp_path / "home", "sum")
    atomic_write_json(store.plan_json, Plan(tasks=[Task(
        id="T1", title="do it", kind="feature", description="d", covers=["AC-1"], check="test")]))
    append_decision(store, "analyst", "assumed X", "the ticket was unclear")
    state = RunState(
        run_id=store.run_id, team="t", phase="done",
        tasks=[TaskState(id="T1", title="do it", status="merged", commit="abc")],
        commits=1, started_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    state.tests.baseline_passing = 3
    state.tests.passing = 4
    state.tests.total = 4
    acceptance = Acceptance(criteria=[
        AcceptanceCriterion(id="AC-1", statement="works", type="logic",
                            source_quote="works", how_to_verify="call it"),
        AcceptanceCriterion(id="AC-0", statement="existing keeps working",
                            type="non_functional", source_quote=None, how_to_verify="ratchet"),
    ])
    write_summary(store, state, acceptance, minutes=1.5, pr_url="local://x")
    text = store.summary_md.read_text()
    assert "## Outcome" in text
    assert "✅ AC-1" in text  # covered by a merged task
    assert "AC-0" not in text.split("## Tests")[0]  # non_functional not listed under What was built
    assert "assumed X" in text  # decisions trail included
    assert "baseline: 3" in text


# --- helpers ---------------------------------------------------------------


def test_task_branch_is_sibling_not_child() -> None:
    run_id = "20261212-000000-x-abcd"
    assert task_branch(run_id, "T1") == f"factory/{run_id}-T1"
    assert not task_branch(run_id, "T1").startswith(f"factory/{run_id}/")


def test_spec_excerpt_trims_large_specs() -> None:
    small = "# Spec\n## Goal\nsmall"
    assert spec_excerpt(small, ["AC-1"]) == small
    big = "# Spec\n## Goal\ngoal line\n" + "filler line\n" * 5000 + "mentions AC-7 here\n"
    excerpt = spec_excerpt(big, ["AC-7"])
    assert len(excerpt) < len(big)
    assert "## Goal" in excerpt
    assert "AC-7" in excerpt
