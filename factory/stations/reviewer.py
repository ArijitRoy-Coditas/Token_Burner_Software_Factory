"""Reviewer station (SPEC §5.1 station 6, §6.7, §12): an independent, read-only
review of one task's change after its task gate passed and before it is merged.

The Reviewer runs on the native engine in the task worktree with the read-only
tools ``list_files``, ``read_file``, ``search`` and ``diff`` (§8.4). Its inputs
are the task, the spec excerpt for the task's acceptance criteria, the repo map
and a gate summary built here from the gate result. Hidden tests never reach it:
they live in the run directory, outside the worktree the path policy confines it
to, and the gate summary carries no hidden-test check output.

``changes`` becomes bounded, actionable feedback for the next builder run (it
counts against ``task_max_builder_runs``). A required review that cannot run
(no valid output after the engine and station repairs) returns ``None`` and the
caller fails closed: the task is not approved.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired

from factory.gates.integrity import run_git
from factory.models import GateResult, Review, Task, check_dependency_decisions
from factory.runstore import RunStore, atomic_write_json
from factory.stations.agents import AgentOutcome, run_role

FEEDBACK_MAX_ISSUES = 8
ISSUE_MAX_CHARS = 300
FEEDBACK_MAX_CHARS = 2400
_HIDDEN_CHECKS = frozenset({"hidden_tests"})  # never shown to the Reviewer


@dataclass
class ReviewRun:
    outcome: AgentOutcome
    review: Review | None  # None: the required review could not run (fail closed)
    round: int


def prior_rounds(store: RunStore, task_id: str) -> int:
    """Reviews already written for this task (resume keeps counting)."""
    return len(list(store.task_dir(task_id).glob("review-*.json")))


def gate_summary(gate: GateResult) -> str:
    """What the Reviewer may know about the gate: check names and pass/fail,
    installed dependencies and standards warnings. No command output and no
    hidden-test results."""
    lines: list[str] = []
    for c in gate.checks:
        if c.name in _HIDDEN_CHECKS:
            continue
        lines.append(f"- {c.name}: {'passed' if c.passed else 'failed'}")
        for f in c.warnings:
            lines.append(f"  - standards warning: {_clip(str(f), ISSUE_MAX_CHARS)}")
    deps = gate.dependencies_installed
    if deps:
        lines.append("Installed dependencies (decide each one in dependency_decisions):")
        lines.extend(f"- {_clip(d.model_dump_json(), ISSUE_MAX_CHARS)}" for d in deps)
    else:
        lines.append("Installed dependencies: none")
    return "\n".join(lines)


def small_review_diff(worktree: Path, base: str, env: Mapping[str, str]) -> str | None:
    """Use a complete, bounded committed patch, or keep the existing tools."""
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
    ref = f"{base}..HEAD"
    try:
        stat = run_git(worktree, [*args, "--numstat", ref, "--"], env)
        rows = [row.split("\t", 2) for row in stat.stdout.splitlines()]
        if (stat.returncode or not rows or len(rows) > 8 or any(
            len(row) < 3 or not row[0].isdigit() or not row[1].isdigit() for row in rows
        )):
            return None
        if sum(int(row[0]) + int(row[1]) for row in rows) > 240:
            return None
        patch = run_git(worktree, [*args, ref, "--"], env)
    except (OSError, TimeoutExpired):
        return None
    if patch.returncode or not patch.stdout.strip() or len(patch.stdout) > 12000:
        return None
    if any("Subproject commit " in line for line in patch.stdout.splitlines()):
        return None
    return re.sub(r"(?i)<(?=/?data(?:\s|>))", lambda _m: r"\u003c", patch.stdout)


# A blocking issue that calls a file absent, although the inline patch adds or edits
# it, is not grounded in the material the Reviewer was given (§23.27).
_ABSENT = re.compile(
    r"\b(?:not found|does not exist|doesn't exist|do not exist|don't exist|not present|no such file"
    r"|(?:is|are|was|were) missing(?=\s*(?:[.,;:)!]|$|from\b|in the\b))"
    r"|missing (?:from|in) the (?:repo|repository|working directory|worktree|branch|diff))",
    re.IGNORECASE,
)


def patch_files(patch: str) -> set[str]:
    """Repository-relative paths a unified git patch adds or edits."""
    files: set[str] = set()
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            files.add(line[len("+++ b/"):].strip())
    return files


def check_grounded_in_patch(review: Review, patch: str) -> list[str]:
    """Repair messages for blocking issues that call a file in the patch missing."""
    files = patch_files(patch)
    errors: list[str] = []
    for issue in review.issues:
        if issue.severity != "blocking" or not _ABSENT.search(issue.message):
            continue
        named = {issue.file} if issue.file else set()
        named |= {f for f in files if f in issue.message or Path(f).name in issue.message}
        hit = sorted(f for f in named if f in files)
        if hit:
            errors.append(
                f"Blocking issue on {', '.join(hit)} says the file is missing, but the complete patch in "
                "your prompt adds or edits it, so it exists in the task branch. Review the code shown in "
                "the patch instead; drop the issue if the code is correct."
            )
    return errors


def run_review(*, client, store: RunStore, config, task: Task, spec_excerpt: str, repo_map: str,
               gate: GateResult, worktree: Path, base: str, env: Mapping[str, str],
               events, round_no: int) -> ReviewRun:
    """Run one review round; write ``review-<round_no>.json`` when it is valid."""
    installed = [d.name for d in gate.dependencies_installed]
    opt_in = config.roles.reviewer and config.roles.reviewer.inline_small_diff
    inline_diff = small_review_diff(worktree, base, env) if opt_in else None

    def validate(output) -> list[str]:
        errors = check_dependency_decisions(output, installed)  # type: ignore[arg-type]
        if inline_diff is not None:
            errors += check_grounded_in_patch(output, inline_diff)  # type: ignore[arg-type]
        return errors

    outcome = run_role(
        client=client, store=store, config=config, role="reviewer",
        model=config.model_for_role("reviewer"), output_model=Review,
        template_vars={
            "task": task.model_dump_json(indent=2),
            "spec_excerpt": spec_excerpt,
            "repo_map": repo_map,
            "gate_summary": gate_summary(gate),
            "inline_diff": inline_diff,
        },
        workdir=worktree, write_base=None, env=env,
        transcript_ident=task.id, task_id=task.id, max_steps=config.limits.agent_max_steps,
        diff_base=base, events=events, extra_validate=validate, transcript_start=round_no,
        finish_only=inline_diff is not None,
    )
    review: Review | None = outcome.output  # type: ignore[assignment]
    if review is not None:
        review = focus_review(review, changed_files(worktree, base, env))
        atomic_write_json(store.review_json(task.id, round_no), review)
    if events is not None:
        events.emit("review", task=task.id, detail={
            "round": round_no,
            "verdict": review.verdict if review else None,
            "ok": review is not None,
            "blocking": sum(i.severity == "blocking" for i in review.issues) if review else 0,
            "status": outcome.result.status,
        })
    return ReviewRun(outcome=outcome, review=review, round=round_no)


MAX_BLOCKING = 5


def changed_files(worktree: Path, base: str, env: Mapping[str, str]) -> set[str]:
    from factory.gates.integrity import run_git

    proc = run_git(worktree, ["diff", "--name-only", f"{base}..HEAD"], env)
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def focus_review(review: Review, changed: set[str]) -> Review:
    """Code-enforced review discipline (§23.50; live run 20261212-123251: 100+ "blocking"
    issues, repeated, on files the task never touched, so no builder run could pass):
    duplicates are merged, a blocking issue on a file this task did not change becomes
    minor, and only the first MAX_BLOCKING blocking issues stay blocking. The verdict
    becomes approve when nothing blocking is left."""
    seen: set[tuple] = set()
    issues = []
    blocking = 0
    for issue in review.issues:
        key = (issue.file, issue.line, " ".join(issue.message.split())[:120].lower())
        spot = (issue.file, issue.line) if issue.severity == "blocking" and issue.file and issue.line else None
        if key in seen or (spot is not None and spot in seen):
            continue  # the same text, or a second blocking issue on the same line
        seen.add(key)
        if spot is not None:
            seen.add(spot)
        if issue.severity == "blocking":
            outside = bool(issue.file) and bool(changed) and issue.file not in changed
            if outside or blocking >= MAX_BLOCKING:
                issue = issue.model_copy(update={"severity": "minor"})
            else:
                blocking += 1
        issues.append(issue)
    verdict = review.verdict if blocking else "approve"
    try:
        return review.model_copy(update={"issues": issues, "verdict": verdict})
    except ValueError:
        return review


def feedback_for_builder(review: Review) -> str:
    """Blocking issues as a short, bounded list the Builder can act on."""
    blocking = [i for i in review.issues if i.severity == "blocking"]
    lines = ["The independent review asked for changes. Fix every blocking issue:"]
    for i in blocking[:FEEDBACK_MAX_ISSUES]:
        where = f"{i.file}:{i.line}" if i.file and i.line else (i.file or "")
        rule = f" [{i.rule}]" if i.rule else ""
        head = " ".join(x for x in (where, rule.strip()) if x)
        lines.append(f"- {head}: {_clip(i.message, ISSUE_MAX_CHARS)}" if head else f"- {_clip(i.message, ISSUE_MAX_CHARS)}")
    if len(blocking) > FEEDBACK_MAX_ISSUES:
        lines.append(f"- ({len(blocking) - FEEDBACK_MAX_ISSUES} more blocking issue(s) not shown)")
    rejected = [d.name for d in review.dependency_decisions if not d.approved]
    if rejected:
        lines.append("Rejected dependencies (stop using them): " + ", ".join(rejected))
    return _clip("\n".join(lines), FEEDBACK_MAX_CHARS)


def notes_text(review: Review) -> str:
    """Minor issues, for decisions.md when a task is approved with notes."""
    minor = [_clip(i.message, ISSUE_MAX_CHARS) for i in review.issues if i.severity == "minor"]
    return "; ".join(minor[:FEEDBACK_MAX_ISSUES]) or "none"


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"
