"""Wrong hidden tests and partial delivery (SPEC §23.28).

Live run 20261211-224221 (Nemotron Super 120B): a correct clamp merged, but the
Tester had written ``clamp(1, 0, 10) == 0`` and a test of ``in_range`` (never in
the ticket); the Fixer could not flag them without inventing a task, the re-check
was never built, and the whole run was reported failed."""

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.engines.base import AgentResult
from factory.models import (
    Acceptance,
    AcceptanceCriterion,
    FinalGateResult,
    FixerOutput,
    GateCheck,
    HiddenTestFile,
    HiddenTestManifest,
    HiddenTestResult,
    RunState,
    TaskState,
    TesterRecheckOutput as RecheckOutput,
)
from factory.orchestrator import Orchestrator, RunFailed, partial_pr_body
from factory.runstore import RunStore
from factory.stations import recheck as rc
from factory.stations.agents import AgentOutcome
from factory.stations.fixer import validate_fixer_output
from factory.stations.tester import base_definitions_at, invented_imports

SPEC = "Add clamp(value, low, high) to calc.py. Endpoints are inclusive. clamp(1, 3, 7) returns 3."


# --- invented imports at Tester time ------------------------------------------


def test_import_of_a_name_the_spec_never_gives_is_rejected() -> None:
    src = "from calc import clamp, in_range\n\ndef test_ac_4():\n    assert in_range(1, 1, 10)\n"
    errors = invented_imports("test_hidden_batch4.py", src, SPEC, {"add"})
    assert len(errors) == 1 and "'in_range'" in errors[0] and "spec never names it" in errors[0]


def test_spec_names_base_code_stdlib_and_test_tools_are_allowed() -> None:
    src = ("import pytest\nfrom os import path\nfrom unittest.mock import patch\n"
           "from calc import add, clamp\nfrom . import helpers\nfrom calc import *\n")
    assert invented_imports("t.py", src, SPEC, {"add"}) == []


def test_name_must_match_as_a_whole_word() -> None:
    assert invented_imports("t.py", "from calc import clamp_value\n", SPEC, set())
    assert invented_imports("t.py", "from calc import lamp\n", SPEC, set())


def test_base_definitions_are_read_from_the_base_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "calc.py").write_text("LIMIT = 3\n\ndef add(a, b):\n    return a + b\n\nclass Calc:\n    pass\n")
    (repo / "broken.py").write_text("def (:\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    (repo / "calc.py").write_text("def later():\n    pass\n")  # working tree changes are not the base
    names = base_definitions_at(repo, head, {"PATH": "/usr/bin:/bin"})
    assert names == {"LIMIT", "add", "Calc"}
    assert base_definitions_at(repo, None, {}) == set()


# --- the Fixer may dispute without inventing a task -----------------------------

FAILING = ["test_hidden_batch1::test_ac_1_clamp_returns_low_when_value_below_low", "::test_hidden_batch4"]


def test_fixer_may_return_only_suspect_tests() -> None:
    out = FixerOutput(tasks=[], suspect_hidden_tests=["test_hidden_batch1::test_ac_1_clamp_returns_low_when_value_below_low"])
    assert validate_fixer_output(out, [], FAILING) == []


def test_fixer_must_return_a_task_or_a_suspect() -> None:
    errors = validate_fixer_output(FixerOutput(), [], FAILING)
    assert len(errors) == 1 and "suspect_hidden_tests" in errors[0]


def test_fixer_suspect_must_name_a_failing_hidden_test() -> None:
    errors = validate_fixer_output(FixerOutput(suspect_hidden_tests=["test_made_up"]), [], FAILING)
    assert any("unknown: test_made_up" in e for e in errors)


# --- mapping suspects to files ---------------------------------------------------

MANIFEST = HiddenTestManifest(files=[
    HiddenTestFile(target_path="test_hidden_batch1.py", stored_as="files/test_hidden_batch1.py", covers=["AC-1"]),
    HiddenTestFile(target_path="test_hidden_batch4.py", stored_as="files/test_hidden_batch4.py", covers=["AC-4"]),
])
RESULTS = [
    HiddenTestResult(name=FAILING[0], passed=False, message="assert 1 == 0", covers=["AC-1"],
                     file="test_hidden_batch1.py"),
    HiddenTestResult(name="test_hidden_batch1::test_ac_1_high", passed=True, covers=["AC-1"],
                     file="test_hidden_batch1.py"),
    HiddenTestResult(name=FAILING[1], passed=False, message="ImportError", covers=["AC-4"]),  # no file: stem
]


def test_suspects_map_to_their_files_once() -> None:
    grouped = rc.disputed_files(["test_ac_1_clamp_returns_low_when_value_below_low", "test_hidden_batch4"],
                                RESULTS, MANIFEST, already=[])
    assert set(grouped) == {"test_hidden_batch1.py", "test_hidden_batch4.py"}
    assert [r.name for r in grouped["test_hidden_batch1.py"]] == [FAILING[0]]  # a passing test is never disputed
    again = rc.disputed_files(["test_hidden_batch4"], RESULTS, MANIFEST, already=["test_hidden_batch4.py"])
    assert again == {}


# --- the re-check itself ----------------------------------------------------------

OLD = "from calc import clamp\n\ndef test_ac_1_low():\n    assert clamp(1, 0, 10) == 0\n"
NEW = "from calc import clamp\n\ndef test_ac_1_low():\n    assert clamp(-1, 0, 10) == 0\n"


def _store(tmp_path: Path) -> RunStore:
    store = RunStore(tmp_path / "home", "20261211-224221-in-the-exist-bbf6")
    store.hidden_files_dir.mkdir(parents=True)
    (store.hidden_files_dir / "test_hidden_batch1.py").write_text(OLD)
    return store


def _fake_role(output, seen: dict):
    def run_role(**kw):
        seen.update(kw)
        result = AgentResult(status="done", output=output, transcript_path=Path("x"), steps=1, tokens_in=3,
                             tokens_out=2, cost_usd=0.0, duration_s=0.0, error=None)
        return AgentOutcome(result=result, output=output)
    return run_role


ACCEPTANCE = Acceptance(criteria=[
    AcceptanceCriterion(id="AC-1", statement="clamp returns low when value is below low", type="logic",
                        source_quote="Endpoints are inclusive.", how_to_verify="call clamp"),
    AcceptanceCriterion(id="AC-4", statement="endpoints inclusive", type="logic",
                        source_quote="Endpoints are inclusive.", how_to_verify="call clamp"),
])


def _recheck(tmp_path, monkeypatch, output):
    store = _store(tmp_path)
    seen: dict = {}
    monkeypatch.setattr(rc, "run_role", _fake_role(output, seen))
    res = rc.run_recheck(SimpleNamespace(), store, SimpleNamespace(model_for_role=lambda r: "m",
                                                                    limits=SimpleNamespace(agent_max_steps=4)),
                         f=MANIFEST.files[0], failing=[RESULTS[0]], spec_text=SPEC, acceptance=ACCEPTANCE,
                         runner="pytest", defined={"add"})
    return store, seen, res


def test_rewrite_replaces_the_stored_file_and_is_recorded(tmp_path, monkeypatch) -> None:
    out = RecheckOutput(decision="rewritten", reason="1 is inside [0, 10], so clamp returns 1", source=NEW)
    store, seen, res = _recheck(tmp_path, monkeypatch, out)
    assert res.decision == "rewritten"
    assert (store.hidden_files_dir / "test_hidden_batch1.py").read_text() == NEW
    record = rc.load_rechecks(store).files
    assert [(r.target_path, r.decision) for r in record] == [("test_hidden_batch1.py", "rewritten")]
    # Independence: finish only, the file's own criteria, and never the implementation's values.
    assert seen["finish_only"] is True and seen["role"] == "tester_recheck"
    assert "assert 1 == 0" not in seen["template_vars"]["failures"]
    assert "AssertionError" in seen["template_vars"]["failures"]
    assert "AC-4" not in seen["template_vars"]["acceptance"]


def test_keep_leaves_the_file_unchanged(tmp_path, monkeypatch) -> None:
    out = RecheckOutput(decision="keep", reason="matches the spec")
    store, _, res = _recheck(tmp_path, monkeypatch, out)
    assert res.decision == "keep"
    assert (store.hidden_files_dir / "test_hidden_batch1.py").read_text() == OLD


def test_rewrite_needs_source() -> None:
    with pytest.raises(ValueError, match="needs source"):
        RecheckOutput(decision="rewritten", reason="x")


def test_rewrite_is_validated_like_a_hidden_test() -> None:
    f = MANIFEST.files[0]
    def check(src: str) -> list[str]:
        return rc.validate_rewrite(RecheckOutput(decision="rewritten", reason="r", source=src), f, OLD, SPEC, set())
    assert check(NEW) == []
    assert "unchanged" in check(OLD)[0]
    assert "does not compile" in check("def (:\n")[0]
    assert any("in_range" in e for e in check(NEW + "from calc import in_range\n"))
    assert any("AC id" in e for e in check("from calc import clamp\n\ndef test_low():\n    assert clamp(-1, 0, 10) == 0\n"))


# --- partial instead of failed ------------------------------------------------------


def _state(*statuses: str) -> RunState:
    now = datetime.now(timezone.utc)
    return RunState(run_id="20261211-224221-in-the-exist-bbf6", team="t", started_at=now, updated_at=now,
                    tasks=[TaskState(id=f"T{i}", title=f"task {i}", status=s) for i, s in enumerate(statuses, 1)])


def _gate(failing_rows: list[str], hidden: list[HiddenTestResult]) -> FinalGateResult:
    rows = ["build", "tests", "ratchet", "hidden_tests", "secrets"]
    return FinalGateResult(passed=not failing_rows, hidden_tests=hidden,
                           checks=[GateCheck(name=r, passed=r not in failing_rows) for r in rows])


def _decide(state: RunState, gate: FinalGateResult) -> str:
    calls: list[str] = []
    fake = SimpleNamespace(state=state, _finish_partial=lambda result, reason: calls.append(reason))
    try:
        Orchestrator._partial_or_fail(fake, gate, "why")  # type: ignore[arg-type]
    except RunFailed:
        return "failed"
    return "partial" if calls else "?"


def test_merged_work_with_only_hidden_failures_is_partial() -> None:
    assert _decide(_state("merged"), _gate(["hidden_tests"], RESULTS)) == "partial"


def test_incomplete_tasks_with_a_green_gate_are_partial() -> None:
    assert _decide(_state("merged", "failed", "skipped"), _gate([], [])) == "partial"


def test_broken_existing_behaviour_is_never_partial() -> None:
    for row in ("build", "tests", "ratchet", "secrets"):
        assert _decide(_state("merged"), _gate([row, "hidden_tests"], RESULTS)) == "failed", row


def test_nothing_merged_or_no_hidden_test_passing_is_failed() -> None:
    assert _decide(_state("failed"), _gate(["hidden_tests"], RESULTS)) == "failed"
    all_red = [r.model_copy(update={"passed": False}) for r in RESULTS]
    assert _decide(_state("merged"), _gate(["hidden_tests"], all_red)) == "failed"


def test_partial_pr_body_is_honest() -> None:
    record = rc.RecheckRecord(target_path="test_hidden_batch4.py", decision="keep", reason="matches")
    body = partial_pr_body(_state("merged", "failed"), _gate(["hidden_tests"], RESULTS), [record], "why")
    assert body.startswith("**Partial delivery: not every check passed.**")
    assert "1 of 3 passing" in body and "T2 task 2 (failed)" in body
    assert FAILING[0] in body and "test_hidden_batch4.py: keep" in body


# --- end to end through the orchestrator (FakeLLM, real gates and git) --------------


def test_disputed_wrong_hidden_test_is_rewritten_and_the_run_is_done(tmp_path: Path) -> None:
    from factory.events import read_events

    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_disputed")
    assert outcome == "done"
    state = store.load_state()
    assert state.hidden.passing == state.hidden.total == 2
    assert [t.id for t in state.tasks] == ["T1"]  # no invented fix task
    assert "assert subtract(4, 4) == 0" in (store.hidden_files_dir / "test_subtract_hidden.py").read_text()
    decisions = store.decisions_md.read_text()
    assert "rewrote disputed hidden test test_subtract_hidden.py" in decisions
    # The re-check never saw the implementation's values.
    recheck = store.transcript("tester_recheck", "test_subtract_hidden", 1).read_text()
    assert "assert 0 == 8" not in recheck and "AssertionError" in recheck
    assert not any(e.type == "tool_call" and e.role == "tester_recheck" for e in read_events(store.events_jsonl))


def test_kept_disputed_test_with_merged_work_ends_partial_with_a_pr(tmp_path: Path) -> None:
    from factory.events import read_events

    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_disputed_keep")
    assert outcome == "partial"
    state = store.load_state()
    assert state.phase == "partial" and state.tasks[0].status == "merged"
    assert (state.hidden.passing, state.hidden.total) == (1, 2)
    prs = [e.detail for e in read_events(store.events_jsonl) if e.detail.get("action") == "open_pr"]
    assert len(prs) == 1 and prs[0]["title"].startswith("factory (partial):")
    summary = store.summary_md.read_text()
    assert "Partial: merged work handed over with a PR" in summary
    assert "kept disputed hidden test test_subtract_hidden.py" in store.decisions_md.read_text()


def test_compact_tester_output_with_an_invented_import_is_sent_back(tmp_path: Path) -> None:
    from factory.models import TesterCompactFile, TesterCompactOutput
    from factory.stations.tester import validate_compact_output

    out = TesterCompactOutput(files=[TesterCompactFile(
        target_path="test_hidden_batch4.py", covers=["AC-4"],
        source="from calc import in_range\n\n\ndef test_ac_4_inclusive():\n    assert in_range(1, 1, 10)\n")])
    only_ac4 = Acceptance(criteria=[ACCEPTANCE.criteria[1]])
    errors = validate_compact_output(out, only_ac4, "pytest", tmp_path, SPEC)
    assert any("'in_range'" in e for e in errors)
    assert not any("'in_range'" in e for e in validate_compact_output(out, only_ac4, "pytest", tmp_path))
