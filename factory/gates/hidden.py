"""Hidden tests (SPEC §6.4, §11.7 step 3): copy them into a throwaway worktree,
run them, map results to AC ids. Fails closed.

Hidden tests live in ``runs/<id>/hidden_tests/files/`` and are copied only into
``red/`` and ``gate/`` (never ``wt/`` or ``repo/``), so no Builder can read them.
Model-facing text (the gate row) carries only test names, AC ids and the
failure's exception class; the JUnit message stays in ``final_gate-<n>.json``.
"""

import re
import shutil
from pathlib import Path

from factory.gates.runner import RunEnv, TestOutcome, junit_messages, run_test_target
from factory.models import Acceptance, Commands, GateCheck, HiddenTestFile, HiddenTestManifest, HiddenTestResult

# Criteria that hidden tests must cover (§6.3: non_functional gets none; ui is UI checks, §11.5).
HIDDEN_AC_TYPES = ("api", "logic")
AC_IN_NAME = re.compile(r"AC[-_ ]?(\d+)", re.IGNORECASE)
_MAX_LISTED = 20  # failing tests listed in feedback (bounded, §6.8)


def required_acs(acceptance: Acceptance) -> list[str]:
    return [c.id for c in acceptance.criteria if c.type in HIDDEN_AC_TYPES]


def uncovered(acceptance: Acceptance, files: list[HiddenTestFile]) -> list[str]:
    covered = {ac for f in files for ac in f.covers}
    return [ac for ac in required_acs(acceptance) if ac not in covered]


class HiddenTargetError(ValueError):
    """A hidden test destination that would replace an existing file or leave the worktree."""


def target_problem(worktree: Path, target_path: str) -> str | None:
    """Why ``target_path`` may not receive a hidden test in ``worktree``: it
    already exists (a tracked or Builder file would be replaced), or a parent is
    a symlink (e.g. the linked ``node_modules``/``.venv``, shared with every
    worktree: the test would land outside, where Builders can read it)."""
    root = worktree.resolve()
    current = worktree
    for part in Path(target_path).parts[:-1]:
        current = current / part
        if current.is_symlink():
            return f"{target_path}: '{part}/' is a symlink out of the worktree"
    target = worktree / target_path
    if target.is_symlink() or target.exists():
        return f"{target_path}: a file with this path already exists in the repo; choose a new name"
    if not target.parent.resolve().is_relative_to(root):
        return f"{target_path}: resolves outside the worktree"
    return None


def copy_hidden(files_root: Path, manifest: HiddenTestManifest, worktree: Path) -> None:
    """Copy every hidden file to its ``target_path``, never over an existing file
    and never through a symlink. Raises ``FileNotFoundError`` if a stored file is
    missing and :class:`HiddenTargetError` for a refused destination."""
    for f in manifest.files:
        source = files_root.parent / f.stored_as
        if not source.is_file():
            raise FileNotFoundError(f"hidden test file missing: {f.stored_as}")
        problem = target_problem(worktree, f.target_path)
        if problem:
            raise HiddenTargetError(problem)
        target = worktree / f.target_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _covers(test_id: str, file_covers: list[str]) -> list[str]:
    """The criteria one executed test is tied to: the AC ids in its name (within
    the file's covers), or the file's single criterion. A test in a file covering
    several criteria with no AC id in its name is tied to none (§23.22)."""
    name = test_id.split("::")[-1]
    named = [f"AC-{m}" for m in AC_IN_NAME.findall(name)]
    if named:
        return [ac for ac in named if ac in file_covers]
    return list(file_covers) if len(file_covers) == 1 else []


_KIND = re.compile(r"^([A-Za-z_][\w.]*?(?:Error|Exception|Failure|Exit|Interrupt))\b")


def failure_kind(message: str | None) -> str:
    """A model-safe label for a hidden test failure: the exception class only.
    JUnit messages quote assertions with expected values and inputs (pytest:
    ``assert 8 == 2 / where 8 = subtract(5, 3)``), which would disclose the
    hidden test to the Fixer and, through its tasks, the Builder (§23.22)."""
    text = (message or "").strip()
    if text.startswith("assert"):
        return "AssertionError"
    match = _KIND.match(text)
    return match.group(1).rsplit(".", 1)[-1] if match else "failed"


def run_file(commands: Commands, renv: RunEnv, f: HiddenTestFile) -> tuple[TestOutcome, list[HiddenTestResult]]:
    outcome = run_test_target(commands, renv, f.target_path)
    messages = junit_messages(renv.workdir, commands.runner) if outcome.parsed else {}
    results = [HiddenTestResult(name=tid, passed=tid in outcome.passing, covers=_covers(tid, f.covers),
                                message=None if tid in outcome.passing else messages.get(tid, "failed"),
                                file=f.target_path)
               for tid in sorted(outcome.passing | outcome.failing)]
    return outcome, results


def run_hidden(commands: Commands, renv: RunEnv, manifest: HiddenTestManifest | None,
               files_root: Path, acceptance: Acceptance) -> tuple[GateCheck, list[HiddenTestResult]]:
    """Copy and run the hidden tests in ``renv.workdir``. The row fails when any
    hidden test fails, and fails closed when a required AC has no hidden test, the
    tests cannot be run, or a file executes no test."""
    problems: list[str] = []
    results: list[HiddenTestResult] = []
    if manifest is None:
        return _row(["hidden_tests/manifest.json is missing or invalid: nothing checks the acceptance criteria"]), []
    missing = uncovered(acceptance, manifest.files)
    if missing:
        problems.append("no hidden test covers " + ", ".join(missing))
    if manifest.files and not commands.test_single:
        problems.append(f"the {commands.runner} runner has no test_single command, so hidden tests cannot run")
    else:
        try:
            copy_hidden(files_root, manifest, renv.workdir)
        except (FileNotFoundError, HiddenTargetError) as exc:
            problems.append(str(exc))
        else:
            for f in manifest.files:
                outcome, file_results = run_file(commands, renv, f)
                results += file_results
                if outcome.timed_out:
                    problems.append(f"hidden tests timed out: {f.target_path}")
                elif not file_results:
                    problems.append(f"hidden test file executed no tests (exit code {outcome.exit_code}): "
                                    f"{f.target_path}")
                elif outcome.exit_code != 0 and all(r.passed for r in file_results):
                    problems.append(f"hidden test run exited {outcome.exit_code} although every parsed "
                                    f"test passed: {f.target_path}")
            untied = [ac for ac in required_acs(acceptance)
                      if ac not in missing and not any(ac in r.covers for r in results)]
            if untied:
                problems.append("no executed hidden test is tied to " + ", ".join(untied)
                                + " (skipped tests, and tests without the AC id in their name in a file "
                                "covering several criteria, do not count)")
    failing = [r for r in results if not r.passed]
    for r in failing[:_MAX_LISTED]:
        problems.append(f"hidden test failed: {r.name} ({', '.join(r.covers) or 'no AC'}): "
                        f"{failure_kind(r.message)}")
    if len(failing) > _MAX_LISTED:
        problems.append(f"… and {len(failing) - _MAX_LISTED} more failing hidden tests")
    passing = sum(r.passed for r in results)
    row = GateCheck(name="hidden_tests", passed=not problems, passing=passing, total=len(results),
                    output_tail="\n".join(problems) or None)
    return row, results


def _row(problems: list[str]) -> GateCheck:
    return GateCheck(name="hidden_tests", passed=False, output_tail="\n".join(problems))
