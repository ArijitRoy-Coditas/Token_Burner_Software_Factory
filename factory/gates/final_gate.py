"""Final check on the merged run branch (SPEC §11.7 step 2, §23.20).

Each task gate judged one task on its own branch. Before the run may end
``done``, the merged tree in ``repo/`` is checked once more with the same rules:

- build, lint and the test suite are **ratcheted** against ``baseline.json``
  (§11.2), so a repo that was red at baseline can still finish: a test that
  failed at baseline may still fail; a test that passed at baseline, or one any
  task added, must pass;
- every merged task's own ``check`` is re-run on the merged tree and must still
  check something and pass (a later task may have undone an earlier task's fix
  of a test that was red at baseline, which the ratchet alone allows);
- the Tester's hidden tests (§6.4) are copied in **after** the suite, so the
  ratchet never counts them, and run one file at a time; they fail closed
  (``gates/hidden.run_hidden``).

It runs in the throwaway ``gate/`` worktree (the only place besides ``red/``
hidden tests are copied to). UI checks and secrets/standards over the whole
diff are not done yet (§23.21).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.gates.ratchet import build_passes, lint_passes
from factory.gates.runner import RunEnv, TestOutcome, run_build, run_lint, run_tests
from factory.gates.hidden import run_hidden
from factory.gates.task_gate import check_task, gate_feedback, ratchet_check, tests_check
from factory.models import Acceptance, Baseline, Commands, FinalGateResult, GateCheck, HiddenTestManifest


@dataclass(frozen=True)
class Hidden:
    """The Tester's output for the final gate. ``manifest`` None = missing (fails closed)."""

    manifest: HiddenTestManifest | None
    files_root: Path
    acceptance: Acceptance


def run_final_check(
    repo: Path,
    commands: Commands,
    baseline: Baseline,
    env: Mapping[str, str],
    merged_checks: Sequence[tuple[str, str]],
    *,
    hidden: Hidden | None = None,
    timeout_s: float = 600.0,
    max_lines: int = 200,
) -> tuple[FinalGateResult, TestOutcome]:
    """Check the merged tree in ``repo`` (the ``gate/`` worktree when hidden tests
    run). ``merged_checks`` is ``(task_id, check)`` for every merged task.
    Returns ``final_gate.json`` and the suite outcome (for counts)."""
    renv = RunEnv(Path(repo), env, timeout_s, max_lines)
    checks: list[GateCheck] = []

    build = run_build(commands, renv)
    if build.ran:
        passed = build_passes(baseline, build)
        checks.append(GateCheck(name="build", passed=passed, duration_s=build.duration_s,
                                output_tail=None if passed else build.output_tail))

    lint = run_lint(commands, renv)
    if lint.ran:
        passed = lint_passes(baseline, lint)
        checks.append(GateCheck(name="lint", passed=passed, duration_s=lint.duration_s,
                                output_tail=None if passed else lint.output_tail))

    tests = run_tests(commands, renv)
    if tests.ran:
        checks.append(tests_check(baseline, tests))
        checks.append(ratchet_check(baseline, commands, renv, tests))

    for task_id, check in merged_checks:
        row = check_task(check, commands, renv, build, lint, tests)
        if row is not None:
            checks.append(row.model_copy(update={"output_tail": f"{task_id}: {row.output_tail}"
                                                 if row.output_tail else None}))

    hidden_results = []
    if hidden is not None:  # after the suite: the ratchet must never see hidden tests
        row, hidden_results = run_hidden(commands, renv, hidden.manifest, hidden.files_root, hidden.acceptance)
        checks.append(row)

    passed = all(c.passed for c in checks)
    result = FinalGateResult(passed=passed, checks=checks, hidden_tests=hidden_results,
                             feedback_for_builder="" if passed else gate_feedback(checks))
    return result, tests
