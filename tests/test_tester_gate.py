"""Independent Tester gate (SPEC §6.4, §11.7, §23.21), end to end with FakeLLM.

Hidden acceptance tests are written before planning from the spec and the base
commit, stored outside every worktree, run on the merged run branch, fed back to
the Fixer as names and JUnit messages only, bounded by ``final_gate_max_cycles``,
and fail closed.
"""

from pathlib import Path

import pytest

from factory.events import read_events
from factory.gates.hidden import run_hidden
from factory.gates.runner import RunEnv, write_test_commands
from factory.models import (
    Acceptance,
    AcceptanceCriterion,
    Commands,
    FinalGateResult,
    HiddenTestFile,
    HiddenTestManifest,
)
from factory import models
from factory.sandbox.env import scrubbed_env
from factory.stations.tester import validate_tester_output

from tests import gitfix
from tests.e2e_helpers import run_scenario
from tests.gitfix import git

HIDDEN = "test_subtract_hidden.py"
HIDDEN_LINE = "assert subtract(5, 3) == 2"  # a line of hidden test source


def _final(store, n: int) -> FinalGateResult:
    return FinalGateResult.model_validate_json(store.final_gate_json(n).read_text())


def _transcripts(store, role: str) -> str:
    return "".join(p.read_text(errors="replace") for p in store.transcripts_dir.rglob(f"{role}*"))


def _roles_called(store) -> set[str]:
    return {e.role for e in read_events(store.events_jsonl) if e.type == "model_call" and e.role}


def test_hidden_tests_are_written_at_base_kept_out_of_reach_and_pass_on_merge(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e")
    assert outcome == "done"

    manifest = HiddenTestManifest.model_validate_json(store.manifest_json.read_text())
    assert [(f.target_path, f.covers) for f in manifest.files] == [(HIDDEN, ["AC-1"])]
    assert manifest.red_check.ran and manifest.red_check.unexpected_passes == []  # red at base
    assert HIDDEN_LINE in (store.hidden_files_dir / HIDDEN).read_text()

    # Never in the run clone, on any branch, or in any worktree the Builder used.
    assert git(store.repo_dir, "log", "--all", "--format=%h", "--", HIDDEN).stdout == ""
    assert not list(store.workspace_dir.rglob(HIDDEN))
    builder_text = _transcripts(store, "builder")
    assert "subtract" in builder_text and HIDDEN_LINE not in builder_text

    final = _final(store, 1)
    assert final.passed and [(r.passed, r.covers) for r in final.hidden_tests] == [(True, ["AC-1"])]
    assert (store.load_state().hidden.passing, store.load_state().hidden.total) == (1, 1)


def test_failing_hidden_test_gets_one_bounded_fix_cycle(tmp_path: Path) -> None:
    # T1's own gate passes (nothing tests subtract), the hidden AC-1 test does not.
    outcome, store, _ = run_scenario(tmp_path, "e2e_fixer")
    assert outcome == "done"

    first, second = _final(store, 1), _final(store, 2)
    assert not first.passed and "AC-1" in first.feedback_for_builder
    assert second.passed
    state = store.load_state()
    assert state.final_gate_cycles == 1
    assert [(t.id, t.status) for t in state.tasks] == [("T1", "merged"), ("T2", "merged")]
    # The Fixer and the fix Builder saw the failure, never the hidden source.
    assert "test_ac1_subtract_returns_a_minus_b" in _transcripts(store, "fixer")
    seen = _transcripts(store, "fixer") + _transcripts(store, "builder-T2")
    assert "Make subtract return a - b" in seen and HIDDEN_LINE not in seen
    assert "AssertionError" in seen and "8 == 2" not in seen  # no hidden assertion values (§23.22)


def test_no_fix_cycles_left_fails_closed(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_fixer", limits={"final_gate_max_cycles": 0})

    assert outcome == "failed"
    assert not _final(store, 1).passed
    assert "fixer" not in _roles_called(store)
    assert "after 0 fix cycle(s)" in (store.load_state().stuck_on or "")


def test_tester_without_tests_fails_the_run_before_planning(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_no_tester")

    assert outcome == "failed"
    state = store.load_state()
    assert state.tester.status == "failed" and "tester failed" in (state.stuck_on or "")
    assert not {"planner", "builder"} & _roles_called(store)


# --- the hidden gate on its own (§23.22): each case went green before -----------

PYTEST = write_test_commands(Commands(runner="pytest"))
TWO_ACS = Acceptance(criteria=[
    AcceptanceCriterion(id=f"AC-{n}", statement="s", type="logic", source_quote="q", how_to_verify="v")
    for n in (1, 2)
])
REPO = {"conftest.py": "", "calc.py": "def sub(a, b):\n    return a + b\n",
        "test_calc.py": "def test_existing():\n    assert True\n"}
PASS_BOTH = "def test_ac1():\n    assert True\n\n\ndef test_ac2():\n    assert True\n"


def _hidden(tmp_path: Path, src: str, *, target: str = "test_a_hidden.py", covers=("AC-1", "AC-2")):
    repo = tmp_path / "repo"
    gitfix.init_repo(repo, REPO)
    root = tmp_path / "hidden" / "files"
    (root / target).parent.mkdir(parents=True, exist_ok=True)
    (root / target).write_text(src)
    manifest = HiddenTestManifest(files=[HiddenTestFile(target_path=target, stored_as=f"files/{target}",
                                                        covers=list(covers))])
    row, _ = run_hidden(PYTEST, RunEnv(repo, scrubbed_env(tmp_path / "home"), 60.0, 200), manifest, root, TWO_ACS)
    return repo, row


def test_the_hidden_gate_passes_when_every_criterion_ran_and_passed(tmp_path: Path) -> None:
    _, row = _hidden(tmp_path, PASS_BOTH)
    assert row.passed, row.output_tail
    assert (row.passing, row.total) == (2, 2)


@pytest.mark.parametrize(("src", "says"), [
    (  # AC-2's only test is skipped
        "import pytest\n\n\ndef test_ac1():\n    assert True\n\n\n@pytest.mark.skip(reason='x')\n"
        "def test_ac2():\n    assert False\n",
        "no executed hidden test is tied to AC-2"),
    (  # one untied test in a file covering two criteria
        "def test_one():\n    assert True\n", "no executed hidden test is tied to AC-1, AC-2"),
    (  # the runner exits non-zero after writing only passes
        "import atexit, os\natexit.register(lambda: os._exit(3))\n\n\n" + PASS_BOTH,
        "exited 3 although every parsed test passed"),
])
def test_the_hidden_gate_fails_closed(tmp_path: Path, src: str, says: str) -> None:
    _, row = _hidden(tmp_path, src)
    assert not row.passed and says in (row.output_tail or "")


def test_a_hidden_test_never_replaces_a_tracked_file(tmp_path: Path) -> None:
    repo, row = _hidden(tmp_path, PASS_BOTH, target="test_calc.py")
    assert not row.passed and "already exists" in (row.output_tail or "")
    assert (repo / "test_calc.py").read_text() == REPO["test_calc.py"]


def test_a_hidden_test_never_lands_in_a_linked_dependency_dir(tmp_path: Path) -> None:
    shared = tmp_path / "shared_node_modules"
    shared.mkdir()
    repo = tmp_path / "repo"
    gitfix.init_repo(repo, REPO)
    (repo / "node_modules").symlink_to(shared)
    root = tmp_path / "hidden" / "files"
    (root / "node_modules").mkdir(parents=True)
    (root / "node_modules" / "test_x_hidden.py").write_text(PASS_BOTH)
    manifest = HiddenTestManifest(files=[HiddenTestFile(
        target_path="node_modules/test_x_hidden.py", stored_as="files/node_modules/test_x_hidden.py",
        covers=["AC-1", "AC-2"])])
    row, _ = run_hidden(PYTEST, RunEnv(repo, scrubbed_env(tmp_path / "home"), 60.0, 200), manifest, root, TWO_ACS)
    assert not row.passed and "symlink" in (row.output_tail or "")
    assert not any(shared.iterdir())


def test_model_facing_failures_carry_no_assertion_values(tmp_path: Path) -> None:
    src = "from calc import sub\n\n\ndef test_ac1():\n    assert sub(5, 3) == 2\n\n\ndef test_ac2():\n    assert True\n"
    _, row = _hidden(tmp_path, src)
    tail = row.output_tail or ""
    assert not row.passed and "test_ac1 (AC-1): AssertionError" in tail
    assert "== 2" not in tail and "8" not in tail and "5, 3" not in tail


def test_tester_is_asked_to_repair_a_colliding_or_untied_file(tmp_path: Path) -> None:
    base = tmp_path / "base"
    gitfix.init_repo(base, REPO)
    root = tmp_path / "files"
    root.mkdir()
    (root / "test_calc.py").write_text("def test_ac1():\n    assert True\n")
    (root / "test_b_hidden.py").write_text("def test_one():\n    assert True\n")
    output = models.TesterOutput(files=[models.TesterFile(target_path="test_calc.py", covers=["AC-1"]),
                                 models.TesterFile(target_path="test_b_hidden.py", covers=["AC-1", "AC-2"])])
    errors = validate_tester_output(output, TWO_ACS, root, "pytest", base)
    assert any("test_calc.py" in e and "already exists" in e for e in errors)
    assert any("test_b_hidden.py" in e and "AC-1, AC-2" in e for e in errors)
