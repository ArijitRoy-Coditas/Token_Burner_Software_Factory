"""Final check on the merged run branch (SPEC §11.7 step 2, §23.20).

Each task gate judged one task on its own branch. Before the run may end
``done``, the merged tree in ``repo/`` is checked once more with the same rules:

- build, lint and the test suite are **ratcheted** against ``baseline.json``
  (§11.2), so a repo that was red at baseline can still finish: a test that
  failed at baseline may still fail; a test that passed at baseline, or one any
  task added, must pass;
- every merged task's own ``check`` is re-run on the merged tree and must still
  check something and pass (a later task may have undone an earlier task's fix
  of a test that was red at baseline, which the ratchet alone allows).

Hidden tests, UI checks, secrets/standards over the whole diff and the fixer
loop are M5; until then a failing final check ends the run ``failed``.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from factory.gates.ratchet import build_passes, lint_passes
from factory.gates.runner import RunEnv, TestOutcome, run_build, run_lint, run_tests
from factory.gates.task_gate import check_task, gate_feedback, ratchet_check, tests_check
from factory.models import Baseline, Commands, GateCheck, GateResult


def run_final_check(
    repo: Path,
    commands: Commands,
    baseline: Baseline,
    env: Mapping[str, str],
    merged_checks: Sequence[tuple[str, str]],
    *,
    timeout_s: float = 600.0,
    max_lines: int = 200,
) -> tuple[GateResult, TestOutcome]:
    """Check the merged tree. ``merged_checks`` is ``(task_id, check)`` for every
    merged task. Returns ``final_gate.json`` and the suite outcome (for counts)."""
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

    passed = all(c.passed for c in checks)
    result = GateResult(passed=passed, checks=checks,
                        feedback_for_builder="" if passed else gate_feedback(checks))
    return result, tests
