"""Final check on the merged run branch (SPEC §11.7 step 2, §23.20).

Before this, ``Orchestrator._finalize`` ran the suite on the merged tree only to
record counts and always ended the run ``done``. These prove the merged tree is
ratcheted against the baseline (a red baseline may stay red), every merged
task's own check is re-run there, and a failure ends the run ``failed``.
"""

from pathlib import Path

from factory.gates.final_gate import run_final_check
from factory.gates.runner import RunEnv, record_baseline, write_test_commands
from factory.llm.client import LLMClient
from factory.models import Commands, FinalGateResult, GateResult
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore
from factory.sandbox.env import scrubbed_env
from tests import gitfix
from tests.e2e_helpers import make_config, make_ticket, run_scenario

PYTEST = write_test_commands(Commands(runner="pytest"))
CALC = "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return a + b\n"  # subtract is wrong
TESTS = ("from calc import add, subtract\n\n\ndef test_add():\n    assert add(2, 3) == 5\n\n\n"
         "def test_subtract():\n    assert subtract(5, 3) == 2\n")
RED_REPO = {"conftest.py": "", "calc.py": CALC, "test_calc.py": TESTS}  # test_subtract red at baseline


def _final(tmp_path: Path, files: dict[str, str], change: dict[str, str], merged: list[tuple[str, str]],
           commands: Commands = PYTEST) -> GateResult:
    repo = tmp_path / "repo"
    gitfix.init_repo(repo, files)
    env = scrubbed_env(tmp_path / "home")
    baseline = record_baseline(commands, RunEnv(repo, env, 120.0, 200))
    gitfix.write(repo, change)  # what the merged tasks left on the run branch
    result, _ = run_final_check(repo, commands, baseline, env, merged, timeout_s=120.0)
    return result


def _row(result: GateResult, name: str):
    return [c for c in result.checks if c.name == name]


def test_red_baseline_may_stay_red(tmp_path: Path) -> None:
    result = _final(tmp_path, RED_REPO, {"calc.py": CALC + "\n\nVERSION = 2\n"}, [("T1", "test")])

    assert result.passed, result.feedback_for_builder
    assert _row(result, "tests")[0].passing == 1  # test_subtract still fails, as at baseline


def test_a_baseline_passing_test_lost_on_the_merged_tree_fails(tmp_path: Path) -> None:
    broken = CALC.replace("return a + b\n\n\ndef", "return a * b\n\n\ndef")  # add broken
    result = _final(tmp_path, RED_REPO, {"calc.py": broken}, [("T1", "test")])

    assert not result.passed
    assert _row(result, "ratchet")[0].lost == ["test_calc::test_add"]


def test_a_test_added_in_the_run_must_pass_on_the_merged_tree(tmp_path: Path) -> None:
    added = {"test_more.py": "from calc import add\n\n\ndef test_more():\n    assert add(1, 1) == 3\n"}
    result = _final(tmp_path, RED_REPO, added, [("T1", "test")])

    assert not result.passed
    assert _row(result, "ratchet")[0].newly_failing == ["test_more::test_more"]


def test_a_merged_tasks_own_check_is_re_run(tmp_path: Path) -> None:
    # T1 fixed the red test_subtract (its check); the merged tree no longer has the
    # fix. The ratchet allows it (red at baseline), the task's check does not.
    result = _final(tmp_path, RED_REPO, {"calc.py": CALC + "\n"},
                    [("T1", "test_single:test_calc.py::test_subtract"), ("T2", "test")])

    assert _row(result, "ratchet")[0].passed
    assert not result.passed
    assert "T1: the task's check did not pass" in result.feedback_for_builder


def test_a_merged_check_that_cannot_run_fails(tmp_path: Path) -> None:
    files = {"app.py": "X = 1\n"}
    result = _final(tmp_path, files, {"app.py": "X = 2\n"}, [("T1", "test"), ("T2", "build")],
                    commands=Commands(runner="generic"))

    assert not result.passed
    texts = [c.output_tail or "" for c in _row(result, "task_check")]
    assert any(t.startswith("T1:") and "no test command" in t for t in texts)
    assert any(t.startswith("T2:") and "no build command" in t for t in texts)


def test_run_whose_merged_tree_undoes_a_task_ends_failed(tmp_path: Path) -> None:
    # Public run path: T1 fixes test_subtract (check test_single), T2 "tidies" calc.py
    # and reintroduces the bug. T2's gate passes (test_subtract was red at baseline).
    source = tmp_path / "source"
    gitfix.init_repo(source, RED_REPO)
    config = make_config(tmp_path, "e2e_final", {"task_max_builder_runs": 1})
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "ticket.md"),
                                  repo_source=source, skip_doctor=True)
        outcome = orch.run()

    store = RunStore.open(config.home_path(), orch.store.run_id)
    state = store.load_state()
    assert outcome == "failed"
    assert [(t.id, t.status) for t in state.tasks] == [("T1", "merged"), ("T2", "merged")]
    assert "final gate failed" in (state.stuck_on or "")
    final = FinalGateResult.model_validate_json(store.final_gate_json(1).read_text())
    assert not final.passed
    assert "T1: the task's check did not pass" in final.feedback_for_builder
    assert store.summary_md.exists()


def test_a_good_run_passes_the_final_check(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e")

    assert outcome == "done"
    final = FinalGateResult.model_validate_json(store.final_gate_json(1).read_text())
    assert final.passed
    assert store.load_state().tests.passing == 1
