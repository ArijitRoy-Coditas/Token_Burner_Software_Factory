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
from factory.runstore import RunStore, atomic_write_json, atomic_write_text
from factory.stations.agents import AgentOutcome, run_role
from factory.tools.diff import GENERATED_EXCLUDES

FEEDBACK_MAX_ISSUES = 8
P1_FEEDBACK_MAX = 3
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
        stat = run_git(worktree, [*args, "--numstat", ref, "--", ".", *GENERATED_EXCLUDES], env)
        rows = [row.split("\t", 2) for row in stat.stdout.splitlines()]
        if (stat.returncode or not rows or len(rows) > 8 or any(
            len(row) < 3 or not row[0].isdigit() or not row[1].isdigit() for row in rows
        )):
            return None
        if sum(int(row[0]) + int(row[1]) for row in rows) > 240:
            return None
        patch = run_git(worktree, [*args, ref, "--", ".", *GENERATED_EXCLUDES], env)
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
    previous = previous_review(store, task.id, round_no)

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
            "previous_issues": previous_issues_text(previous.review) if previous else None,
        },
        workdir=worktree, write_base=None, env=env,
        transcript_ident=task.id, task_id=task.id, max_steps=config.limits.agent_max_steps,
        diff_base=base, events=events, extra_validate=validate, transcript_start=round_no,
        finish_only=inline_diff is not None,
    )
    review: Review | None = outcome.output  # type: ignore[assignment]
    unverified = 0
    if review is not None:
        evidence = gather_evidence(worktree, base, env, previous, review)
        review = focus_review(review, changed_files(worktree, base, env), evidence=evidence)
        unverified = sum(i.severity == "minor" and i.message.startswith(UNVERIFIED) for i in review.issues)
        atomic_write_json(store.review_json(task.id, round_no), review)
        try:
            head = run_git(worktree, ["rev-parse", "HEAD"], env).stdout.strip()
        except (OSError, TimeoutExpired):
            head = ""
        if head:
            atomic_write_text(review_head_path(store, task.id, round_no), head + "\n")
    if events is not None:
        events.emit("review", task=task.id, detail={
            "round": round_no,
            "verdict": review.verdict if review else None,
            "ok": review is not None,
            "blocking": sum(i.severity == "blocking" for i in review.issues) if review else 0,
            "unverified": unverified,
            "status": outcome.result.status,
        })
    return ReviewRun(outcome=outcome, review=review, round=round_no)


MAX_BLOCKING = 5


def changed_files(worktree: Path, base: str, env: Mapping[str, str]) -> set[str]:
    proc = run_git(worktree, ["diff", "--name-only", f"{base}..HEAD"], env)
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


# --- §23.51 grounded review: a blocking issue must quote code that exists ---------

UNVERIFIED = "[not verified: "
QUOTE_MAX_FILE_BYTES = 2_000_000


@dataclass
class PreviousReview:
    review: Review
    head: str | None  # HEAD the previous round reviewed (review-<n>.head)


@dataclass
class Evidence:
    """What code checks a blocking issue against (all lines whitespace-normalised)."""
    worktree: Path
    added: dict[str, list[str]]                 # lines this task added, base..HEAD
    since_last: dict[str, list[str]] | None     # lines added since the previous round
    previous_quotes: dict[str, list[str]]       # previous round's blocking quotes, per file
    protected: set[str]                         # rejected dependencies: their issues stay


def review_head_path(store: RunStore, task_id: str, n: int) -> Path:
    return store.task_dir(task_id) / f"review-{n}.head"


def previous_review(store: RunStore, task_id: str, round_no: int) -> PreviousReview | None:
    if round_no <= 1:
        return None
    path = store.review_json(task_id, round_no - 1)
    try:
        review = Review.model_validate_json(path.read_text())
    except (OSError, ValueError):
        return None
    head_file = review_head_path(store, task_id, round_no - 1)
    head = head_file.read_text().strip() if head_file.exists() else None
    return PreviousReview(review=review, head=head or None)


def previous_issues_text(review: Review) -> str | None:
    blocking = [i for i in review.issues if i.severity == "blocking"]
    if not blocking:
        return None
    lines = []
    for i in blocking:
        where = f"{i.file}:{i.line}" if i.file and i.line else (i.file or "")
        quote = f" | quote: {_clip(i.quote, 200)}" if i.quote else ""
        lines.append(f"- {where}: {_clip(i.message, ISSUE_MAX_CHARS)}{quote}")
    return "\n".join(lines)


def _norm(text: str) -> str:
    return " ".join(text.split())


def quote_fragments(quote: str) -> list[str]:
    """The quote's meaningful pieces: one per line (or per ' … ' gap), diff markers
    removed, whitespace normalised; pieces with fewer than 3 letters/digits are dropped."""
    frags: list[str] = []
    for raw in re.split(r"\n| … ", quote):
        piece = _norm(raw)
        if piece[:1] in "+-" and piece[:2] not in ("++", "--"):
            piece = piece[1:].strip()  # a line copied from the diff
        if sum(ch.isalnum() for ch in piece) >= 3:
            frags.append(piece)
    return frags


def _found_in(frag: str, lines: list[str]) -> int | None:
    for n, line in enumerate(lines, start=1):
        if frag in line:
            return n
    return None


def added_lines(worktree: Path, base: str, env: Mapping[str, str]) -> dict[str, list[str]] | None:
    """Lines added per file in ``base..HEAD`` (normalised); None when git cannot tell."""
    try:
        proc = run_git(worktree, ["diff", "--no-ext-diff", "--no-color", "-U0", f"{base}..HEAD", "--"], env)
    except (OSError, TimeoutExpired):
        return None
    if proc.returncode:
        return None
    out: dict[str, list[str]] = {}
    current: str | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("+++ "):
            current = line[6:].strip() if line.startswith("+++ b/") else None
            if current is not None:
                out.setdefault(current, [])
        elif current is not None and line.startswith("+"):
            out[current].append(_norm(line[1:]))
    return out


def gather_evidence(worktree: Path, base: str, env: Mapping[str, str],
                    previous: PreviousReview | None, review: Review) -> Evidence | None:
    added = added_lines(worktree, base, env)
    if added is None:
        return None  # no evidence: keep the review as the model wrote it
    since_last = added_lines(worktree, previous.head, env) if previous and previous.head else None
    prev_quotes: dict[str, list[str]] = {}
    if previous is not None:
        for i in previous.review.issues:
            if i.severity == "blocking" and i.file and i.quote:
                prev_quotes.setdefault(i.file, []).extend(quote_fragments(i.quote))
    protected = {d.name for d in review.dependency_decisions if not d.approved}
    return Evidence(worktree=worktree, added=added, since_last=since_last,
                    previous_quotes=prev_quotes, protected=protected)


def _read_lines(worktree: Path, rel: str) -> list[str] | None:
    root = worktree.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > QUOTE_MAX_FILE_BYTES:
        return None
    try:
        return [_norm(line) for line in path.read_text(errors="replace").splitlines()]
    except OSError:
        return None


def check_issue(issue, ev: Evidence) -> tuple[str | None, int | None]:
    """Why a blocking issue cannot be verified (None: verified), and the line its quote is on."""
    if any(issue.mentions(name) for name in ev.protected):
        return None, None  # a rejected dependency always stays blocking
    if not issue.file:
        return "no file named", None
    if not issue.quote or not quote_fragments(issue.quote):
        return "no quote of the code it is about", None
    lines = _read_lines(ev.worktree, issue.file)
    if lines is None:
        return f"{issue.file} is not in the task branch", None
    frags = quote_fragments(issue.quote)
    found = [_found_in(f, lines) for f in frags]
    if any(n is None for n in found):
        return f"the quoted code is not in {issue.file}", None
    added = ev.added.get(issue.file, [])
    if not any(_found_in(f, added) for f in frags):
        return "the quoted code is not part of this task's change", found[0]
    if ev.since_last is not None:
        new = ev.since_last.get(issue.file, [])
        prev = ev.previous_quotes.get(issue.file, [])
        raised = any(f in p or p in f for f in frags for p in prev)
        if not raised and not any(_found_in(f, new) for f in frags):
            return "new in this round, on code that did not change since the last review", found[0]
    return None, found[0]


def focus_review(review: Review, changed: set[str], *, evidence: Evidence | None = None) -> Review:
    """Code-enforced review discipline (§23.50; live run 20261212-123251: 100+ "blocking"
    issues, repeated, on files the task never touched, so no builder run could pass):
    duplicates are merged, a blocking issue on a file this task did not change becomes
    minor, and only the first MAX_BLOCKING blocking issues stay blocking. The verdict
    becomes approve when nothing blocking is left.

    §23.51 (same run: a review invented a ``ReferenceError`` on correct code, and a
    second round raised new complaints on unchanged code): with ``evidence``, a blocking
    issue stays blocking only when its quote is found in the file, on lines this task
    added, and (from round 2) was raised before or sits in code changed since the last
    review. Otherwise it becomes minor, marked "[not verified: …]"."""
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
            why, line = check_issue(issue, evidence) if evidence is not None and not outside else (None, None)
            if why is not None:  # unverified: a note only, never sent to the builder
                issue = issue.model_copy(update={
                    "severity": "minor", "priority": "P2", "message": f"{UNVERIFIED}{why}] {issue.message}"})
            elif outside or blocking >= MAX_BLOCKING:
                issue = issue.model_copy(update={"severity": "minor", "priority": "P1"})
            else:
                if line is not None:
                    issue = issue.model_copy(update={"line": line})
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
        text = _clip(i.message, ISSUE_MAX_CHARS)
        if i.quote:
            text += f" (code: {_clip(_norm(i.quote), 160)})"
        if i.failure:
            text += f" (fails when: {_clip(i.failure, 200)})"
        lines.append(f"- {head}: {text}" if head else f"- {text}")
    if len(blocking) > FEEDBACK_MAX_ISSUES:
        lines.append(f"- ({len(blocking) - FEEDBACK_MAX_ISSUES} more blocking issue(s) not shown)")
    should = [i for i in review.issues if i.severity == "minor" and i.priority == "P1"]
    if should:  # §23.52: worth fixing while the builder is here, but never blocks the merge
        lines.append("Also fix these if it is quick (P1, they do not block the merge):")
        for i in should[:P1_FEEDBACK_MAX]:
            where = f"{i.file}:{i.line}" if i.file and i.line else (i.file or "")
            lines.append(f"- {where}: {_clip(i.message, 200)}" if where else f"- {_clip(i.message, 200)}")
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
