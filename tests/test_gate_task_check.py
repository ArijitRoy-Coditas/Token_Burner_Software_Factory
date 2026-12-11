"""The task's own ``check`` must check something (SPEC §11.1, §23.19).

Before this, a task whose ``check`` was ``test``, ``build`` or ``lint`` passed
the gate (and was merged) when that command was not set or the suite executed
no test: the gate held only ``integrity`` and ``secrets`` rows. These run the
real gate on pytest mini-repos, plus one full FakeLLM run on an empty project.
"""

from pathlib import Path

import pytest

from factory.gates.runner import RunEnv, record_baseline, write_test_commands
from factory.gates.task_gate import GateContext, run_task_gate
from factory.llm.client import LLMClient
from factory.models import Commands, GateResult
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore
from factory.sandbox.env import scrubbed_env
from tests import gitfix
from tests.e2e_helpers import make_config, make_ticket

PYTEST = write_test_commands(Commands(runner="pytest"))
GENERIC = Commands(runner="generic")
REQS = {"requirements.txt": "pytest\n", "conftest.py": "", "app.py": "X = 1\n"}  # conftest: root on sys.path
ONE_TEST = {"tests/test_app.py": "from app import X\n\n\ndef test_x():\n    assert X >= 1\n"}


def _gate(tmp_path: Path, files: dict[str, str], commands: Commands, check: str,
          new_project: bool = False) -> GateResult:
    repo = tmp_path / "repo"
    base = gitfix.init_repo(repo, files)
    env = scrubbed_env(tmp_path / "home")
    baseline = record_baseline(commands, RunEnv(repo, env, 120.0, 200))
    (repo / "app.py").write_text("X = 2\n", encoding="utf-8")  # the builder's change
    ctx = GateContext(workdir=repo, base=base, commands=commands, baseline=baseline, env=env,
                      task_check=check, timeout_s=120.0, max_lines=200, new_project=new_project)
    return run_task_gate(ctx, "builder(T1): change [run 1]")


def _task_check(result: GateResult):
    return next((c for c in result.checks if c.name == "task_check"), None)


@pytest.mark.parametrize(("files", "commands", "check", "says"), [
    (REQS, PYTEST, "test", "executed no tests"),  # pytest collects 0 tests (exit 5)
    ({"app.py": "X = 1\n"}, GENERIC, "test", "no test command"),  # nothing to run at all
    (REQS, PYTEST, "build", "no build command"),
    (REQS, PYTEST, "lint", "no lint command"),
])
def test_a_check_that_checked_nothing_fails_the_gate(
    tmp_path: Path, files: dict[str, str], commands: Commands, check: str, says: str,
) -> None:
    result = _gate(tmp_path, files, commands, check)

    assert not result.passed
    row = _task_check(result)
    assert row is not None and not row.passed
    assert says in (row.output_tail or "")
    assert "nothing checked this task" in result.feedback_for_builder


def test_new_project_feedback_says_how_to_make_tests_runnable(tmp_path: Path) -> None:
    result = _gate(tmp_path, {"app.py": "X = 1\n"}, GENERIC, "test", new_project=True)

    assert not result.passed
    assert "pytest in requirements.txt" in result.feedback_for_builder


def test_a_test_check_that_ran_tests_still_passes(tmp_path: Path) -> None:
    result = _gate(tmp_path, {**REQS, **ONE_TEST}, PYTEST, "test")

    assert result.passed, result.feedback_for_builder
    assert _task_check(result) is None  # judged by the tests/ratchet rows
    tests = next(c for c in result.checks if c.name == "tests")
    assert (tests.passing, tests.total) == (1, 1)


def test_a_set_build_check_is_left_to_the_build_row(tmp_path: Path) -> None:
    commands = PYTEST.model_copy(update={"build": "python -c pass"})
    result = _gate(tmp_path, {**REQS, **ONE_TEST}, commands, "build")

    assert result.passed, result.feedback_for_builder
    assert _task_check(result) is None
    assert any(c.name == "build" and c.passed for c in result.checks)


def test_empty_project_run_never_merges_a_task_nothing_checked(tmp_path: Path) -> None:
    # The public run path on an empty project: the Builder writes calc.py and no
    # tests, so there is no test command. The task's check is `test`; before the
    # fix the gate passed with integrity + secrets only and T1 was merged.
    source = tmp_path / "source"
    gitfix.init_repo(source, {"README.md": "# calc\n"})
    config = make_config(tmp_path, "e2e_empty", {"task_max_builder_runs": 1})
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "ticket.md"),
                                  repo_source=source, skip_doctor=True)
        orch.run()

    store = RunStore.open(config.home_path(), orch.store.run_id)
    assert [(t.id, t.status) for t in store.load_state().tasks] == [("T1", "failed")]
    gate = GateResult.model_validate_json(store.task_gate_json("T1", 1).read_text())
    assert not gate.passed
    row = _task_check(gate)
    assert row is not None and "no test command" in (row.output_tail or "")
    assert not (store.repo_dir / "calc.py").exists()  # nothing unchecked reached the run branch
