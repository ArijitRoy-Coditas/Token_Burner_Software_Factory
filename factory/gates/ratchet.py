"""The ratchet (SPEC §11.2).

The gate is a **ratchet, not "everything green"**: real repos are often red at
baseline, so a change is judged against ``baseline.json`` rather than demanding a
clean suite. These are pure functions over the baseline and the current
build/lint/test outcomes; ``gates/task_gate.py`` turns them into gate checks.

- **Build** must pass if it passed at baseline.
- **Lint** error count must not increase (exit code must not go 0 → non-zero when
  the count isn't parsable).
- **Tests**: ``baseline_passing ⊆ current_passing``, and every test *added in this
  task* must pass. A baseline-passing test that now fails is re-run once on its
  own (flaky re-run) before it counts as lost.
- **Generic runner** (no per-test ids): the parsed failure count must not
  increase; with nothing parsable, the exit code is used only when it was 0 at
  baseline, otherwise the ratchet is weak (doctor warns).
"""

from collections.abc import Callable
from dataclasses import dataclass

from factory.gates.runner import CmdOutcome, LintOutcome, TestOutcome
from factory.models import Baseline

# Re-run one test id (its ``test_single`` arg). True if it passed this time.
RerunSingle = Callable[[str], bool]


def build_passes(baseline: Baseline, build: CmdOutcome) -> bool:
    """Build ratchet: a build that worked at baseline must still work. A build
    that was already broken (or undefined) at baseline never blocks the gate."""
    if not build.ran or not baseline.build_passed:
        return True
    return build.ok


def lint_passes(baseline: Baseline, lint: LintOutcome) -> bool:
    """Lint ratchet: the error count must not increase. When neither the baseline
    nor the current run has a parsable count, the exit code must not go from 0 to
    non-zero."""
    if not lint.ran:
        return True
    if lint.error_count is not None and baseline.lint_error_count is not None:
        return lint.error_count <= baseline.lint_error_count
    if baseline.lint_exit_code == 0:
        return lint.exit_code == 0
    return True  # baseline lint was already non-zero (or unknown): don't block


@dataclass(frozen=True)
class TestRatchet:
    passed: bool
    lost: list[str]  # baseline-passing tests that now fail (after the flaky re-run)
    new_failing: list[str]  # tests added in this task that fail
    reason: str = ""  # only for the generic fallback


def test_ratchet(
    baseline: Baseline, tests: TestOutcome, rerun_single: RerunSingle | None = None
) -> TestRatchet:
    """Apply the test ratchet. With per-test ids: subset rule + new-tests-pass,
    with one flaky re-run of each lost test. Without ids (generic): compare
    failure counts, then fall back to the exit code."""
    if not tests.parsed:
        return _generic_test_ratchet(baseline, tests)

    baseline_passing = set(baseline.passing_tests)
    baseline_all = set(baseline.all_tests)

    lost = sorted(baseline_passing - tests.passing)
    if lost and rerun_single is not None:
        survivors = []
        for tid in lost:
            arg = tests.rerun_args.get(tid)
            if arg and rerun_single(arg):  # flaky: passed on its own re-run
                continue
            survivors.append(tid)
        lost = survivors

    added = tests.all_ids - baseline_all
    new_failing = sorted(added & tests.failing)
    return TestRatchet(passed=not lost and not new_failing, lost=lost, new_failing=new_failing)


def _generic_test_ratchet(baseline: Baseline, tests: TestOutcome) -> TestRatchet:
    if tests.failure_count is not None and baseline.test_failure_count is not None:
        passed = tests.failure_count <= baseline.test_failure_count
        reason = f"failures {tests.failure_count} vs baseline {baseline.test_failure_count}"
        return TestRatchet(passed=passed, lost=[], new_failing=[], reason=reason)
    if baseline.test_exit_code == 0:
        return TestRatchet(
            passed=tests.exit_code == 0, lost=[], new_failing=[],
            reason=f"exit code {tests.exit_code} (baseline was 0)",
        )
    return TestRatchet(  # nothing parsable and baseline was already non-zero: weak
        passed=True, lost=[], new_failing=[],
        reason="generic runner: no per-test results and baseline was not green; ratchet is weak",
    )
