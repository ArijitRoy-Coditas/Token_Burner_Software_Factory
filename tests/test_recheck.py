"""Re-check a finished build and budget behaviour (SPEC §23.38).

Live run 20261212-011836 built Todo v2 correctly (28/28 independent checks) but failed
because QA could not start the app, and the only way on was a full rebuild (~1.3 M
tokens). Run 20261212-013249 then failed its last task only because the budget ran
out before its review, and showed "stuck on: tokens at 95% of budget" while nothing
was stuck."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.engines.base import AgentResult
from factory.models import GateCheck, GateResult, Review, RunState, Task
from factory.orchestrator import Orchestrator, RecheckRefused
from factory.stations import builder as b
from factory.stations import reviewer as r
from factory.stations.agents import AgentOutcome

QA_ON = {"qa": {"enabled": True, "hidden_tests": "off"}}


def _recheck(tmp_path: Path, run_id: str, scenario: str) -> tuple[str, object]:
    from factory.llm.client import LLMClient
    from factory.runstore import RunStore

    from tests.e2e_helpers import make_config

    config = make_config(tmp_path, scenario, extra=QA_ON)
    with LLMClient(config) as client:
        orch = Orchestrator.recheck(config, client, run_id)
        outcome = orch.run()
    return outcome, RunStore.open(config.home_path(), run_id)


def test_a_qa_failure_is_rechecked_without_rebuilding(tmp_path: Path) -> None:
    from factory.events import read_events

    from tests.e2e_helpers import run_scenario

    # First: the code is right, but QA gives no verdicts, so the run fails.
    outcome, store, _ = run_scenario(tmp_path, "e2e_qa_broken", extra=QA_ON)
    assert outcome == "failed"
    before = store.load_state()
    assert [t.status for t in before.tasks] == ["merged"] and before.tokens.in_ > 0

    # Re-check with QA working: no planner, no builder, the final gate and QA only.
    outcome, store = _recheck(tmp_path, store.run_id, "e2e_qa")
    assert outcome == "done"
    after = store.load_state()
    assert after.rechecks == 1 and after.final_gate_cycles == 0
    assert after.budget_tokens_base == before.tokens.in_ + before.tokens.out
    assert after.budget_started_at is not None
    events = read_events(store.events_jsonl)
    start = next(i for i, e in enumerate(events) if e.type == "phase_change" and e.detail.get("reason") == "re-check")
    roles = {e.role for e in events[start:] if e.type == "model_call"}
    assert roles == {"qa"}  # no mapper, analyst, planner, builder or reviewer call after the re-check began
    assert (store.run_dir / "qa" / "qa-2.json").exists()  # the first pass is kept
    assert "re-check 1 requested (was failed)" in store.decisions_md.read_text()


def test_a_task_stopped_only_by_the_budget_is_built_again(tmp_path: Path, monkeypatch) -> None:
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_qa_broken", extra=QA_ON)
    state = store.load_state()
    state.tasks[0] = state.tasks[0].model_copy(update={
        "status": "failed", "builder_runs": 1, "reason": "required review could not run: the run budget is exhausted"})
    store.save_state(state)
    seen: list[str] = []
    monkeypatch.setattr(Orchestrator, "_build_one", lambda self, task: (seen.append(task.id), self._mark_merged(task))[0])
    monkeypatch.setattr(Orchestrator, "_mark_merged", lambda self, task, _s=None: (
        setattr(self._task_state(task.id), "status", "merged"), self._save()), raising=False)
    outcome, store = _recheck(tmp_path, store.run_id, "e2e_qa")
    assert seen == ["T1"] and outcome == "done"


def test_a_real_task_failure_is_not_retried(tmp_path: Path) -> None:
    from tests.e2e_helpers import run_scenario

    _, store, _ = run_scenario(tmp_path, "e2e_qa_broken", extra=QA_ON)
    state = store.load_state()
    state.tasks[0] = state.tasks[0].model_copy(update={"status": "failed", "reason": "the task gate failed (tests)"})
    store.save_state(state)
    outcome, store = _recheck(tmp_path, store.run_id, "e2e_qa")
    assert store.load_state().tasks[0].status == "failed" and outcome == "failed"  # nothing merged, nothing verified


@pytest.mark.parametrize("change, message", [
    ({"phase": "done"}, "is done"),
    ({"phase": "stopped"}, "resume a stopped run"),
])
def test_only_failed_or_partial_runs_can_be_rechecked(tmp_path: Path, change, message) -> None:
    from tests.e2e_helpers import run_scenario

    _, store, _ = run_scenario(tmp_path, "e2e_qa_broken", extra=QA_ON)
    store.save_state(store.load_state().model_copy(update=change))
    with pytest.raises(RecheckRefused, match=message):
        _recheck(tmp_path, store.run_id, "e2e_qa")


def test_an_unfinished_build_cannot_be_rechecked(tmp_path: Path) -> None:
    from tests.e2e_helpers import run_scenario

    _, store, _ = run_scenario(tmp_path, "e2e_qa_broken", extra=QA_ON)
    state = store.load_state()
    state.tasks[0] = state.tasks[0].model_copy(update={"status": "pending"})
    store.save_state(state)
    with pytest.raises(RecheckRefused, match="did not finish building"):
        _recheck(tmp_path, store.run_id, "e2e_qa")


def test_the_budget_warning_is_a_note_never_stuck_on() -> None:
    now = datetime.now(timezone.utc)
    events: list[tuple] = []
    fake = SimpleNamespace(
        state=RunState(run_id="20261212-013249-extend-the-e-dbc4", team="t", started_at=now, updated_at=now),
        budget=SimpleNamespace(add_tokens=lambda i, o: None, warning=lambda: "tokens at 95% of budget"),
        events=SimpleNamespace(emit=lambda *a, **k: events.append((a, k))),
    )
    result = AgentResult(status="done", output=None, transcript_path=Path("x"), steps=1, tokens_in=10,
                         tokens_out=1, cost_usd=0.0, duration_s=0.0, error=None)
    Orchestrator._account(fake, result)  # type: ignore[arg-type]
    Orchestrator._account(fake, result)  # type: ignore[arg-type]
    assert fake.state.stuck_on is None and fake.state.budget_note == "tokens at 95% of budget"
    assert len(events) == 1  # one event when the note changes, not one per call


def test_finished_work_is_still_reviewed_when_the_budget_ran_out(tmp_path: Path, monkeypatch) -> None:
    from tests.test_reviewer import _ctx, _write_review

    def review(**kw):
        _write_review(tmp_path, 1, Review(verdict="approve").model_dump_json())
        return r.ReviewRun(AgentOutcome(AgentResult(status="done", output=None, transcript_path=Path("x"), steps=1,
                                                    tokens_in=1, tokens_out=1, cost_usd=0.0, duration_s=0.0,
                                                    error=None), Review(verdict="approve")), Review(verdict="approve"), 1)
    monkeypatch.setattr(r, "run_review", review)
    task = Task(id="T7", title="tests", kind="test", description="d", check="test", covers=["AC-1"])
    gate = GateResult(passed=True, checks=[GateCheck(name="tests", passed=True)])
    step = b._review_step(_ctx(tmp_path, exhausted=True), task, gate, tmp_path, "base", {}, 0, None)
    assert step.kind == "approved"
