"""Task gate: commit-before-gate (SPEC §11.1, §21).

The orchestrator commits the worktree (``git add -A``, including untracked files)
before any check runs, so every gate check sees the complete change in
``<task base>..HEAD``. These tests use real pytest mini-repos (one green, one red
at baseline) and run the actual gate, proving:

- an untracked new file and a deleted test file are committed before checking,
  and the integrity gate catches the deletion;
- an untracked *failing* test the builder wrote is seen by the test ratchet;
- a repo that is already red at baseline can still pass the gate.
"""

import os
from pathlib import Path

from factory.gates.integrity import run_git
from factory.gates.runner import RunEnv, record_baseline, write_test_commands
from factory.gates.task_gate import GateContext, run_task_gate
from factory.models import Commands
from factory.sandbox.env import scrubbed_env
from tests import gitfix

APP = "src/app.py"
APP_SRC = "VALUE = 1\n"
PASS_TEST = "tests/test_value.py"
PASS_SRC = "def test_value():\n    assert 1 + 1 == 2\n"
FAIL_TEST = "tests/test_broken.py"
FAIL_SRC = "def test_broken():\n    assert 1 + 1 == 3\n"


def _commands() -> Commands:
    return write_test_commands(Commands(runner="pytest"))


def _renv(repo: Path, env: dict[str, str]) -> RunEnv:
    return RunEnv(repo, env, timeout_s=120.0, max_lines=200)


def _context(repo: Path, base: str, env: dict[str, str]) -> GateContext:
    commands = _commands()
    baseline = record_baseline(commands, _renv(repo, env))
    return GateContext(workdir=repo, base=base, commands=commands, baseline=baseline, env=env,
                       timeout_s=120.0, max_lines=200)


def _tracked(repo: Path, env: dict[str, str]) -> set[str]:
    proc = run_git(repo, ["ls-tree", "-r", "--name-only", "HEAD"], env)
    return set(proc.stdout.split())


def _rules(result) -> set[str]:
    out: set[str] = set()
    for check in result.checks:
        out |= {v.rule for v in check.violations}
    return out


def test_gate_commits_untracked_and_deleted_before_integrity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = gitfix.init_repo(repo, {APP: APP_SRC, PASS_TEST: PASS_SRC})
    env = scrubbed_env(tmp_path / "home")
    ctx = _context(repo, base, env)

    # Builder's working tree: a brand-new untracked file, and a deleted test file.
    # Neither is committed — the gate must commit them itself before checking.
    (repo / "src" / "helper.py").write_text("HELPER = 2\n", encoding="utf-8")
    (repo / PASS_TEST).unlink()

    result = run_task_gate(ctx, "builder(T1): change [run 1]")

    tracked = _tracked(repo, env)
    assert "src/helper.py" in tracked  # untracked file was committed (git add -A)
    assert PASS_TEST not in tracked  # the deletion was committed too
    assert not result.passed
    assert "deleted_test_file" in _rules(result)


def test_gate_sees_an_untracked_failing_test(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = gitfix.init_repo(repo, {APP: APP_SRC, PASS_TEST: PASS_SRC})
    env = scrubbed_env(tmp_path / "home")
    ctx = _context(repo, base, env)

    # The builder leaves a new, uncommitted test that fails. Because the gate
    # commits first, the ratchet sees it as a new failing test.
    (repo / FAIL_TEST).write_text(FAIL_SRC, encoding="utf-8")

    result = run_task_gate(ctx, "builder(T1): add a failing test [run 1]")

    assert not result.passed
    ratchet = next(c for c in result.checks if c.name == "ratchet")
    assert any("test_broken" in tid for tid in ratchet.newly_failing)


def test_red_at_baseline_repo_can_still_pass_the_gate(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    # Red baseline: one passing test, one already-failing test.
    base = gitfix.init_repo(repo, {APP: APP_SRC, PASS_TEST: PASS_SRC, FAIL_TEST: FAIL_SRC})
    env = scrubbed_env(tmp_path / "home")
    ctx = _context(repo, base, env)
    assert FAIL_TEST.endswith("test_broken.py") and ctx.baseline.passing_tests  # baseline is red but recorded

    # A clean source change that touches no test and adds no failure.
    (repo / APP).write_text("VALUE = 2\n", encoding="utf-8")

    result = run_task_gate(ctx, "builder(T1): tweak source [run 1]")

    assert result.passed, result.feedback_for_builder
    assert {c.name for c in result.checks} >= {"integrity", "ratchet", "secrets"}
