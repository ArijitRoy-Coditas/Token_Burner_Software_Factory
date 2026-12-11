"""The ratchet (SPEC §11.2, §21): a change is judged against ``baseline.json``,
not demanded to be all-green. Covers the baseline-subset rule, the added-test
rule, the one flaky re-run, and the generic-runner fallback. Pure functions, so
these tests run no subprocesses."""

# Aliased so pytest does not try to collect ``test_ratchet``/``TestOutcome`` as tests.
from factory.gates.ratchet import build_passes, lint_passes
from factory.gates.ratchet import test_ratchet as apply_ratchet
from factory.gates.runner import CmdOutcome, LintOutcome
from factory.gates.runner import TestOutcome as Outcome
from factory.models import Baseline


def _baseline(passing=(), all_tests=None, **kw) -> Baseline:
    passing = list(passing)
    all_tests = list(all_tests) if all_tests is not None else list(passing)
    kw.setdefault("test_parsed", True)
    return Baseline(runner="pytest", passing_tests=passing, all_tests=all_tests, **kw)


def _tests(passing=(), failing=(), skipped=(), rerun=None, **kw) -> Outcome:
    return Outcome(
        ran=True, parsed=True, passing=set(passing), failing=set(failing),
        skipped=set(skipped), rerun_args=dict(rerun or {}), **kw,
    )


# --- test ratchet: subset rule --------------------------------------------


def test_subset_passes_when_all_baseline_tests_still_pass() -> None:
    baseline = _baseline(["a", "b"])
    result = apply_ratchet(baseline, _tests(passing=["a", "b", "c"]))
    assert result.passed and not result.lost and not result.new_failing


def test_a_lost_baseline_test_fails_the_ratchet() -> None:
    baseline = _baseline(["a", "b"])
    result = apply_ratchet(baseline, _tests(passing=["a"], failing=["b"]))
    assert not result.passed and result.lost == ["b"]


def test_an_added_test_that_fails_is_a_new_failure() -> None:
    baseline = _baseline(["a"])
    result = apply_ratchet(baseline, _tests(passing=["a"], failing=["new"]))
    assert not result.passed and result.new_failing == ["new"]
    assert not result.lost  # "new" was not green at baseline, so it is not "lost"


def test_a_test_already_red_at_baseline_is_not_counted() -> None:
    # "old_fail" failed before this task, so its continued failure must not block.
    baseline = _baseline(passing=["a"], all_tests=["a", "old_fail"])
    result = apply_ratchet(baseline, _tests(passing=["a"], failing=["old_fail"]))
    assert result.passed and not result.lost and not result.new_failing


# --- test ratchet: one flaky re-run ---------------------------------------


def test_flaky_rerun_rescues_a_test_that_passes_on_its_own() -> None:
    baseline = _baseline(["a", "b"])
    tests = _tests(passing=["a"], failing=["b"], rerun={"b": "arg-b"})
    reran: list[str] = []

    def rerun_single(arg: str) -> bool:
        reran.append(arg)
        return True  # passed on the lone re-run: flaky, not lost

    result = apply_ratchet(baseline, tests, rerun_single)
    assert result.passed and not result.lost and reran == ["arg-b"]


def test_flaky_rerun_that_still_fails_counts_as_lost() -> None:
    baseline = _baseline(["a", "b"])
    tests = _tests(passing=["a"], failing=["b"], rerun={"b": "arg-b"})
    result = apply_ratchet(baseline, tests, lambda arg: False)
    assert not result.passed and result.lost == ["b"]


# --- generic runner fallback ----------------------------------------------


def test_generic_failure_count_must_not_increase() -> None:
    baseline = _baseline(test_parsed=False, test_failure_count=2)
    ok = apply_ratchet(baseline, Outcome(ran=True, parsed=False, failure_count=2))
    worse = apply_ratchet(baseline, Outcome(ran=True, parsed=False, failure_count=3))
    assert ok.passed and not worse.passed


def test_generic_falls_back_to_exit_code_when_counts_are_unparsable() -> None:
    baseline = _baseline(test_parsed=False, test_exit_code=0)
    green = apply_ratchet(baseline, Outcome(ran=True, parsed=False, exit_code=0))
    red = apply_ratchet(baseline, Outcome(ran=True, parsed=False, exit_code=1))
    assert green.passed and not red.passed


def test_generic_ratchet_is_weak_when_baseline_was_not_green() -> None:
    baseline = _baseline(test_parsed=False, test_exit_code=1)
    result = apply_ratchet(baseline, Outcome(ran=True, parsed=False, exit_code=1))
    assert result.passed and "weak" in result.reason


# --- build ratchet --------------------------------------------------------


def test_build_that_worked_at_baseline_must_still_work() -> None:
    baseline = _baseline(build_passed=True)
    assert build_passes(baseline, CmdOutcome(ran=True, exit_code=0))
    assert not build_passes(baseline, CmdOutcome(ran=True, exit_code=1))


def test_build_already_broken_at_baseline_never_blocks() -> None:
    baseline = _baseline(build_passed=False)
    assert build_passes(baseline, CmdOutcome(ran=True, exit_code=1))


def test_no_build_command_passes() -> None:
    assert build_passes(_baseline(build_passed=None), CmdOutcome(ran=False))


# --- lint ratchet ---------------------------------------------------------


def test_lint_error_count_must_not_increase() -> None:
    baseline = _baseline(lint_error_count=3)
    assert lint_passes(baseline, LintOutcome(ran=True, exit_code=1, error_count=3))
    assert lint_passes(baseline, LintOutcome(ran=True, exit_code=1, error_count=2))
    assert not lint_passes(baseline, LintOutcome(ran=True, exit_code=1, error_count=4))


def test_lint_exit_code_ratchet_when_counts_are_unparsable() -> None:
    baseline = _baseline(lint_exit_code=0)
    assert lint_passes(baseline, LintOutcome(ran=True, exit_code=0))
    assert not lint_passes(baseline, LintOutcome(ran=True, exit_code=1))


def test_lint_already_failing_at_baseline_does_not_block() -> None:
    baseline = _baseline(lint_exit_code=1)
    assert lint_passes(baseline, LintOutcome(ran=True, exit_code=1))


def test_no_lint_command_passes() -> None:
    assert lint_passes(_baseline(), LintOutcome(ran=False))
