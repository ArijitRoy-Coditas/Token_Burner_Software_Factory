"""Task gate (SPEC §11.1): run after every builder run.

The orchestrator commits the worktree first (``git add -A``, including untracked
files) so every check sees the complete change in ``<task base>..HEAD``. Then, in
order: integrity → build → lint → the task's check → full test → ratchet →
secrets → standards. A failing integrity check or a *regressed* build stops the
run (later checks can't be trusted); every other check still runs so the builder
gets complete feedback. The result is ``gate.json`` (§6.8) with a concise
``feedback_for_builder``.

Agents never call git — this is factory code (CLAUDE.md rule 5).
"""

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from factory.gates import integrity as integrity_mod
from factory.gates.integrity import run_git, run_git_checked
from factory.gates.ratchet import TestRatchet, build_passes, lint_passes, test_ratchet
from factory.gates.runner import (
    CmdOutcome,
    LintOutcome,
    RunEnv,
    TestOutcome,
    run_build,
    run_lint,
    run_test_single,
    run_tests,
)
from factory.gates.secrets import check_secrets
from factory.models import Baseline, Commands, Finding, GateCheck, GateResult, InstalledDependency

GIT_USER = ("-c", "user.name=factory", "-c", "user.email=factory@local", "-c", "commit.gpgsign=false")
_FEEDBACK_MAX_CHARS = 4000


class EventSink:
    def emit(self, type: str, **fields: object) -> object:  # pragma: no cover - typing only
        ...


# Optional M12 hook: given the gate context, return a ``standards`` GateCheck or None.
StandardsCheck = Callable[["GateContext"], GateCheck | None]


@dataclass
class GateContext:
    """Everything the task gate needs for one builder run."""

    workdir: Path  # the task worktree
    base: str  # the commit the task branched from
    commands: Commands
    baseline: Baseline
    env: Mapping[str, str]  # scrubbed subprocess env (§10.3)
    task_check: str | None = None  # the task's ``check`` (only test_single adds a step here)
    timeout_s: float = 600.0
    max_lines: int = 200
    dependencies_requested: Sequence[str] = ()  # package names the orchestrator installed
    dependencies_installed: list[InstalledDependency] = field(default_factory=list)
    standards_check: StandardsCheck | None = None
    events: EventSink | None = None
    new_project: bool = False  # the run started from an empty project (§23.17)


# --- commit-before-gate (§11.1) -------------------------------------------


def commit_worktree(workdir: Path, message: str, env: Mapping[str, str]) -> str | None:
    """``git add -A`` then commit. Returns the new commit sha, or None when there
    was nothing to commit. Factory-generated ``.factory/`` output is never committed.
    Raises :class:`~factory.gates.integrity.GitError` if staging or committing fails."""
    _exclude_factory_dir(workdir, env)
    run_git_checked(workdir, ["add", "-A"], env)
    staged = run_git(workdir, ["diff", "--cached", "--quiet"], env)
    if staged.returncode == 0:
        return None  # nothing staged
    # A failed commit must never let the gate check a stale HEAD (it would see an
    # empty or partial diff while the tests run on the uncommitted files).
    run_git_checked(workdir, [*GIT_USER, "commit", "--no-verify", "-q", "-m", message], env)
    head = run_git_checked(workdir, ["rev-parse", "HEAD"], env)
    return head.stdout.strip() or None


# Never committed by commit-before-gate, even if the target repo's .gitignore
# misses them: factory output, Python/pytest caches, and the dependency dirs.
# ``node_modules``/``.venv`` have no trailing slash so the symlinks the factory
# puts in every worktree (§10.5) match too. info/exclude affects only untracked
# files, so a repo that tracks one of these keeps tracking it.
GENERATED_EXCLUDES = (".factory/", "__pycache__/", ".pytest_cache/", "*.pyc", "node_modules", ".venv")


def _exclude_factory_dir(workdir: Path, env: Mapping[str, str]) -> None:
    """Add :data:`GENERATED_EXCLUDES` to the repo's ``info/exclude`` (shared by
    every worktree of the clone; idempotent)."""
    proc = run_git(workdir, ["rev-parse", "--git-path", "info/exclude"], env)
    rel = proc.stdout.strip()
    if not rel:
        return
    exclude = Path(workdir) / rel if not Path(rel).is_absolute() else Path(rel)
    try:
        existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        present = {line.strip() for line in existing.splitlines()}
        missing = [p for p in GENERATED_EXCLUDES if p not in present]
        if missing:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with open(exclude, "a", encoding="utf-8") as f:
                f.write(("" if existing.endswith("\n") or not existing else "\n") + "\n".join(missing) + "\n")
    except OSError:
        pass


# --- the gate -------------------------------------------------------------


def run_task_gate(ctx: GateContext, commit_message: str) -> GateResult:
    """Commit the worktree, run the checks in order, and return ``gate.json``."""
    commit = commit_worktree(ctx.workdir, commit_message, ctx.env)
    if ctx.events and commit:
        ctx.events.emit("commit", task=None, detail={"commit": commit, "message": commit_message})

    renv = RunEnv(ctx.workdir, ctx.env, ctx.timeout_s, ctx.max_lines)
    checks: list[GateCheck] = []

    def finish() -> GateResult:
        passed = all(c.passed for c in checks)
        feedback = "" if passed else gate_feedback(checks)
        result = GateResult(
            passed=passed, checks=checks,
            dependencies_installed=list(ctx.dependencies_installed),
            feedback_for_builder=feedback,
        )
        if ctx.events:
            ctx.events.emit("gate_result", detail={
                "passed": passed, "failed": [c.name for c in checks if not c.passed],
            })
        return result

    # 1. integrity (cheap, first). A cheating diff stops the gate.
    integrity = integrity_mod.check_integrity(
        ctx.workdir, ctx.base, ctx.commands.runner, ctx.env,
        dependencies_requested=ctx.dependencies_requested, new_project=ctx.new_project,
    )
    checks.append(integrity)
    if not integrity.passed:
        return finish()

    # 2. build. A regression (built at baseline, broken now) stops the gate.
    build = run_build(ctx.commands, renv)
    if build.ran:
        passed = build_passes(ctx.baseline, build)
        checks.append(GateCheck(
            name="build", passed=passed, duration_s=build.duration_s,
            output_tail=None if passed else build.output_tail,
        ))
        if not passed:
            return finish()

    # 3. lint (if defined). Does not stop the chain.
    lint = run_lint(ctx.commands, renv)
    if lint.ran:
        passed = lint_passes(ctx.baseline, lint)
        checks.append(GateCheck(
            name="lint", passed=passed, duration_s=lint.duration_s,
            output_tail=None if passed else lint.output_tail,
        ))

    # 5. full test suite: run before the task's check is judged, because a ``test``
    # check is judged by what this run executed.
    tests = run_tests(ctx.commands, renv)

    # 4. the task's own check: ``test_single`` runs here; ``build``/``lint``/``test``
    # are ratcheted by their own steps, but must actually have checked something.
    task_check = _task_check(ctx, renv, build, lint, tests)
    if task_check is not None:
        checks.append(task_check)

    # 5. the suite's row (informational) + 6. ratchet (authoritative for test regressions).
    if tests.ran:
        checks.append(tests_check(ctx.baseline, tests))
        checks.append(ratchet_check(ctx.baseline, ctx.commands, renv, tests))

    # 7. secrets (changed files only).
    checks.append(check_secrets(ctx.workdir, ctx.base, ctx.env))

    # 8. standards (active packs only; wired in M12).
    if ctx.standards_check is not None:
        standards = ctx.standards_check(ctx)
        if standards is not None:
            checks.append(standards)

    return finish()


def _task_check(ctx: GateContext, renv: RunEnv, build: CmdOutcome, lint: LintOutcome,
                tests: TestOutcome) -> GateCheck | None:
    if not ctx.task_check:
        return None
    return check_task(ctx.task_check, ctx.commands, renv, build, lint, tests, new_project=ctx.new_project)


def check_task(check: str, commands: Commands, renv: RunEnv, build: CmdOutcome, lint: LintOutcome,
               tests: TestOutcome, *, new_project: bool = False) -> GateCheck | None:
    """A task's own ``check`` (§11.1), also re-run by the final check on the
    merged tree (§23.20). ``test_single`` is run here. ``build``, ``lint`` and
    ``test`` are judged by their own ratcheted steps, so they add a row only when
    they checked nothing: a check whose command is not set, or a ``test`` suite
    that executed no test. Without this a task passed the gate (and was merged)
    with zero checks run (§23.19)."""
    if check in ("build", "lint"):
        outcome = build if check == "build" else lint
        if outcome.ran:
            return None
        return _unchecked(f"The task's check is `{check}`, but commands.json has no {check} command, "
                          "so nothing checked this task.")
    if check == "test":
        problem = _empty_suite_problem(commands, tests, new_project)
        return None if problem is None else _unchecked(problem)
    if not check.startswith("test_single:"):
        return None
    arg = check.split(":", 1)[1]
    start = time.monotonic()
    passed = run_test_single(commands, renv, arg)
    return GateCheck(
        name="task_check", passed=passed, duration_s=round(time.monotonic() - start, 3),
        output_tail=None if passed else f"the task's check did not pass: {check}",
    )


_NEW_PROJECT_TEST_HINT = (" Add a test for this task and declare the test runner (pytest in requirements.txt "
                          "for Python, or jest/vitest in package.json) so the factory can run it.")


def _empty_suite_problem(commands: Commands, tests: TestOutcome, new_project: bool) -> str | None:
    """Why a ``test`` check checked nothing, or None when it ran tests (or timed
    out, which the ``tests`` row already fails). The ``generic`` runner has no
    per-test results, so only a missing command is detectable there (§11.2)."""
    hint = _NEW_PROJECT_TEST_HINT if new_project else ""
    if not tests.ran:
        return "The task's check is `test`, but no test command is set, so nothing checked this task." + hint
    if tests.timed_out:
        return None
    if tests.parsed:
        if tests.passing or tests.failing:
            return None
        return ("The task's check is `test`, but the test suite executed no tests "
                f"(0 passed, 0 failed, {len(tests.skipped)} skipped), so nothing checked this task." + hint)
    if commands.runner != "generic":
        return (f"The task's check is `test`, but the {commands.runner} test command produced no test "
                f"results (exit code {tests.exit_code}), so nothing checked this task.")
    return None


def _unchecked(message: str) -> GateCheck:
    return GateCheck(name="task_check", passed=False, output_tail=message)


def tests_check(baseline: Baseline, tests: TestOutcome) -> GateCheck:
    """Raw suite result. Informational: the ratchet (not this) decides on test
    regressions, so a flaky test re-run there is not pre-empted here. ``passed``
    is False only when the suite could not produce results (timeout)."""
    newly = sorted(set(baseline.passing_tests) - tests.passing) if tests.parsed else []
    passed = not tests.timed_out
    return GateCheck(
        name="tests", passed=passed,
        passing=len(tests.passing) if tests.parsed else None,
        total=len(tests.all_ids) if tests.parsed else None,
        newly_failing=newly,
        output_tail=tests.output_tail if (not passed or newly) else None,
    )


def ratchet_check(baseline: Baseline, commands: Commands, renv: RunEnv, tests: TestOutcome) -> GateCheck:
    tr: TestRatchet = test_ratchet(
        baseline, tests, lambda arg: run_test_single(commands, renv, arg)
    )
    return GateCheck(
        name="ratchet", passed=tr.passed, lost=tr.lost, newly_failing=tr.new_failing,
        output_tail=tr.reason or None,
    )


# --- feedback -------------------------------------------------------------


def _findings_text(findings: list[Finding]) -> str:
    return "\n".join(
        f"  - [{f.rule}] {f.file}" + (f":{f.line}" if f.line else "") + (f" — {f.message}" if f.message else "")
        for f in findings
    )


def gate_feedback(checks: list[GateCheck]) -> str:
    """Concise, exact errors for the builder's next run (§6.8)."""
    parts: list[str] = []
    for c in checks:
        if c.passed:
            continue
        if c.name == "integrity":
            parts.append("Integrity violations (do not weaken or disable tests, or edit "
                         "CI/test config/lockfiles/dependencies):\n" + _findings_text(c.violations))
        elif c.name == "build":
            parts.append("Build failed:\n" + (c.output_tail or "").strip())
        elif c.name == "lint":
            parts.append("Lint errors increased:\n" + (c.output_tail or "").strip())
        elif c.name == "task_check":
            parts.append(c.output_tail or "The task's check did not pass.")
        elif c.name == "ratchet":
            if c.lost:
                parts.append("These tests passed at baseline but now fail: " + ", ".join(c.lost))
            if c.newly_failing:
                parts.append("These tests you added do not pass: " + ", ".join(c.newly_failing))
            if not c.lost and not c.newly_failing and c.output_tail:
                parts.append("Test ratchet failed: " + c.output_tail)
        elif c.name == "secrets":
            parts.append("Possible secrets in changed files (remove them):\n" + _findings_text(c.findings))
        elif c.name == "hidden_tests":
            parts.append("Acceptance tests failed:\n" + (c.output_tail or "").strip())
        elif c.name == "standards":
            parts.append("Standards violations:\n" + _findings_text(c.blocked))
        elif c.name == "qa":
            parts.append("QA found criteria not met by the running app:\n" + (c.output_tail or "").strip())
        else:
            parts.append(f"{c.name} failed.")
    return "\n\n".join(parts)[:_FEEDBACK_MAX_CHARS]
