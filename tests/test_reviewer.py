"""M6 independent Reviewer at the post-task-gate / pre-merge seam (SPEC §5.1
station 6, §6.7, §12): one FakeLLM end-to-end rejection → repair → approve run,
plus unit tests for fail-closed, skip-is-not-pass, bounded feedback and the
hidden-test boundary."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.engines.base import AgentResult
from factory.events import read_events
from factory.models import GateCheck, GateResult, Review, ReviewIssue, Task
from factory.stations import builder as b
from factory.stations import reviewer as r
from factory.stations.agents import AgentOutcome
from factory.tools.registry import tools_for_role

from tests.e2e_helpers import run_scenario


def test_review_changes_send_builder_back_then_approve(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_review")
    assert outcome == "done"
    t1 = store.load_state().tasks[0]
    # Gate passed twice; the first review asked changes, costing one more builder run.
    assert (t1.status, t1.builder_runs) == ("merged", 2)

    first = Review.model_validate_json(store.review_json("T1", 1).read_text())
    second = Review.model_validate_json(store.review_json("T1", 2).read_text())
    assert (first.verdict, second.verdict) == ("changes", "approve")
    assert not store.review_json("T1", 3).exists()

    # The blocking issue reached the second builder run; the minor one did not.
    transcript = store.transcript("builder", "T1", 2).read_text()
    assert "The independent review asked for changes" in transcript
    assert "subtract(2, 5) == -3" in transcript
    assert "consider a docstring" not in transcript

    # The reviewer ran read-only in the task worktree and never saw hidden tests.
    review_prompt = store.transcript("reviewer", "T1", 1).read_text()
    assert str(store.hidden_tests_dir) not in review_prompt
    assert "hidden_tests:" not in review_prompt
    assert set(tools_for_role("reviewer")) == {"list_files", "read_file", "search", "diff", "finish"}

    events = [e for e in read_events(store.events_jsonl) if e.type == "review"]
    assert [(e.detail["round"], e.detail["verdict"]) for e in events] == [(1, "changes"), (2, "approve")]
    assert (store.repo_dir / "test_subtract.py").exists()
    assert "T1: approved by review round 2" in store.decisions_md.read_text()


# --- unit tests for the seam ------------------------------------------------


def _ctx(tmp_path: Path, max_rounds: int = 2, exhausted: bool = False, review_exhausted: str = "fail"):
    store = SimpleNamespace(
        decisions_md=tmp_path / "decisions.md",
        task_dir=lambda tid: tmp_path / "tasks" / tid,
        review_json=lambda tid, n: tmp_path / "tasks" / tid / f"review-{n}.json",
    )
    budget = SimpleNamespace(exhausted=lambda: exhausted, add_tokens=lambda i, o: None)
    config = SimpleNamespace(limits=SimpleNamespace(review_max_rounds=max_rounds, review_exhausted=review_exhausted))
    return SimpleNamespace(store=store, budget=budget, config=config, client=None, spec_text="",
                           repo_map_text="", events=None)


_TASK = Task(id="T1", title="t", kind="feature", description="d", check="test", covers=["AC-1"])
_GATE = GateResult(passed=True, checks=[GateCheck(name="tests", passed=True)])


def _result(status: str = "invalid_output") -> AgentResult:
    return AgentResult(status=status, output=None, transcript_path=Path("x"), steps=1, tokens_in=5,
                       tokens_out=1, cost_usd=0.0, duration_s=0.0, error="bad")


def test_required_review_that_cannot_run_fails_closed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(r, "run_review", lambda **kw: r.ReviewRun(AgentOutcome(_result(), None), None, 1))
    step = b._review_step(_ctx(tmp_path), _TASK, _GATE, tmp_path, "base", {}, 0, None)
    assert step.kind == "unavailable" and step.rounds == 0
    assert "fail closed" in (tmp_path / "decisions.md").read_text()

    step = b._review_step(_ctx(tmp_path, exhausted=True), _TASK, _GATE, tmp_path, "base", {}, 0, None)
    assert step.kind == "unavailable"


def test_skipped_review_is_recorded_as_skipped_not_approved(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(r, "run_review", lambda **kw: (_ for _ in ()).throw(AssertionError("ran")))
    step = b._review_step(_ctx(tmp_path, max_rounds=0), _TASK, _GATE, tmp_path, "base", {}, 0, None)
    assert step.kind == "skipped"
    assert "review skipped" in (tmp_path / "decisions.md").read_text()


def test_feedback_is_bounded_and_blocking_only() -> None:
    issues = [ReviewIssue(severity="blocking", file="a.py", line=i + 1, message="x" * 1000) for i in range(20)]
    issues.append(ReviewIssue(severity="minor", message="taste"))
    text = r.feedback_for_builder(Review(verdict="changes", issues=issues))
    assert len(text) <= r.FEEDBACK_MAX_CHARS
    assert "taste" not in text
    assert "more blocking issue(s) not shown" in text or text.endswith("…")


def test_gate_summary_omits_hidden_test_output() -> None:
    gate = GateResult(passed=True, checks=[
        GateCheck(name="tests", passed=True),
        GateCheck(name="hidden_tests", passed=False, output_tail="SECRET_ASSERTION in hidden/test_x.py"),
    ])
    summary = r.gate_summary(gate)
    assert "tests: passed" in summary
    assert "hidden" not in summary and "SECRET_ASSERTION" not in summary


def _never_review(**kw):
    raise AssertionError("no review round may run once rounds are exhausted")


def _write_review(tmp_path: Path, n: int, text: str) -> None:
    path = tmp_path / "tasks" / "T1" / f"review-{n}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.mark.parametrize("last", [
    Review(verdict="changes", issues=[ReviewIssue(severity="blocking", message="still wrong")]).model_dump_json(),
    None,                # review-2.json missing
    "{not json",         # review-2.json unreadable
])
def test_exhausted_rounds_never_auto_approve_without_an_approving_review(tmp_path: Path, monkeypatch,
                                                                         last: str | None) -> None:
    monkeypatch.setattr(r, "run_review", _never_review)
    if last is not None:
        _write_review(tmp_path, 2, last)
    step = b._review_step(_ctx(tmp_path, max_rounds=2), _TASK, _GATE, tmp_path, "base", {}, 2, None)
    assert step.kind == "rounds_exhausted"
    assert "without approval" in step.feedback
    assert "fail closed" in (tmp_path / "decisions.md").read_text()


def test_exhausted_rounds_approve_with_notes_when_configured(tmp_path: Path, monkeypatch) -> None:
    # AC-7.3 default: after the rounds, a passing gate approves; open issues become notes.
    monkeypatch.setattr(r, "run_review", _never_review)
    _write_review(tmp_path, 2, Review(verdict="changes", issues=[
        ReviewIssue(severity="blocking", file="a.py", line=3, message="still wrong")]).model_dump_json())
    ctx = _ctx(tmp_path, max_rounds=2, review_exhausted="approve_with_notes")
    step = b._review_step(ctx, _TASK, _GATE, tmp_path, "base", {}, 2, None)
    assert step.kind == "approved"
    assert "approved with notes" in (tmp_path / "decisions.md").read_text()


def test_exhausted_rounds_with_an_approving_last_review_approve(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(r, "run_review", _never_review)
    _write_review(tmp_path, 2, Review(verdict="approve").model_dump_json())
    step = b._review_step(_ctx(tmp_path, max_rounds=2), _TASK, _GATE, tmp_path, "base", {}, 2, None)
    assert step.kind == "approved"


def test_inline_review_uses_a_complete_committed_small_patch_or_falls_back(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from factory.stations import reviewer

    patch = "diff --git a/app.py b/app.py\n-added = False\n+added = True\n+# <literal> and a < b > c\n+# </data>\n"
    replies = iter([SimpleNamespace(returncode=0, stdout="2\t1\tapp.py\n"),
                    SimpleNamespace(returncode=0, stdout=patch),
                    SimpleNamespace(returncode=0, stdout="500\t0\tapp.py\n"),
                    SimpleNamespace(returncode=0, stdout="-\t-\tasset.bin\n")])
    monkeypatch.setattr(reviewer, "run_git", lambda *args: next(replies))
    encoded = reviewer.small_review_diff(tmp_path, "base", {})
    assert encoded and encoded.replace(r"\u003c", "<") == patch
    assert "a < b > c" in encoded and "</data>" not in encoded
    assert reviewer.small_review_diff(tmp_path, "base", {}) is None
    assert reviewer.small_review_diff(tmp_path, "base", {}) is None


def test_inline_reviewer_keeps_independent_reject_and_repair_before_merge(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_review", roles={"reviewer": {"inline_small_diff": True}})
    assert outcome == "done"
    first = store.transcript("reviewer", "T1", 1).read_text()
    assert "complete_committed_diff" in first and "+def subtract" in first
    assert "hidden_tests:" not in first
    assert [Review.model_validate_json(store.review_json("T1", n).read_text()).verdict
            for n in (1, 2)] == ["changes", "approve"]
    assert store.load_state().tasks[0].status == "merged"
