"""Builder station and the per-task build loop (SPEC §12, §5.1 station 6).

For one task: create its worktree off the current run-branch HEAD, then loop the
Builder agent → task gate (commit-before-gate, §11.1) → Reviewer (M6). A gate
pass goes to the independent read-only Reviewer (``stations/reviewer.py``):
``approve`` makes the task ``approved``; ``changes`` re-runs the Builder with the
blocking issues (a builder run like any other); once ``review_max_rounds``
reviews are used, only a readable approving last review approves; a last
``changes`` or a missing/unreadable review fails closed. ``review_max_rounds: 0``
skips review and says so. A required review that cannot run fails the task closed. A
gate fail re-runs the Builder with ``feedback_for_builder``. A builder run that
makes no change, is ``blocked``, or ends without a valid finish counts as a run
with a corrective note. After ``task_max_builder_runs`` runs the task is
``failed`` (§5.3). Agents never call git — worktrees and commits are factory code.

Work is never thrown away while it is not in git (§12, §23.16): the factory
commits a checkpoint to the task branch after every file the Builder writes and
at the end of every builder run; a resumed task continues on its existing branch
(uncommitted files in a leftover worktree are committed first); a failed task's
worktree is removed only after its work is committed, and its branch is kept.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from factory.budgets import Budget
from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.integrity import GitError, run_git
from factory.gates.task_gate import GIT_USER, GateContext, commit_worktree, run_task_gate
from factory.llm.client import LLMClient
from factory.models import (
    Baseline,
    BuilderOutput,
    BuilderReport,
    Commands,
    DependencyRequest,
    GateCheck,
    GateResult,
    InstalledDependency,
    Review,
    Task,
)
from factory.runstore import RunStore, atomic_write_json, read_model_or_none
from factory.sandbox.env import scrubbed_env
from factory.stations import reviewer as reviewer_station
from factory.stations.agents import run_role
from factory.reporting.summary import append_decision
from factory.stations.new_project import prepare_worktree
from factory.tools.run import runnable_names
from factory.stations.baseline import link_worktree_deps

SPEC_EXCERPT_MAX_CHARS = 12000  # ~3,000 tokens (§8.3)


def task_branch(run_id: str, task_id: str) -> str:
    """Task branch name. SPEC §12 writes ``factory/<run_id>/<task_id>``, but that
    collides with the run branch ``factory/<run_id>`` as a git ref (a ref file and a
    ref directory of the same name cannot coexist). We use a sibling name instead
    (§23.6)."""
    return f"factory/{run_id}-{task_id}"


FAIL_REASON_MAX_CHARS = 600
SATISFIED_REASON = ("already done by earlier work: the Builder needed no change and the task's check "
                    "passes on the current code")


@dataclass
class TaskResult:
    status: str  # "approved" | "satisfied" (no change needed, gate passed) | "failed"
    builder_runs: int
    branch: str | None = None
    commit: str | None = None  # last task-branch commit (the trail)
    gate: GateResult | None = None
    dependencies_installed: list[InstalledDependency] = field(default_factory=list)
    # How the change was reviewed: "approved" (Reviewer approved), "skipped"
    # (review_max_rounds: 0), "unavailable" (a required review could not run) or
    # "rounds_exhausted" (no approval within review_max_rounds): both fail closed;
    # None (never reached).
    review: str | None = None
    review_rounds: int = 0
    reason: str | None = None  # why a task failed, when not the builder-run budget


@dataclass
class BuildContext:
    client: LLMClient
    store: RunStore
    config: FactoryConfig
    repo: Path
    commands: Commands
    baseline: Baseline
    spec_text: str
    repo_map_text: str
    sandbox_home: Path
    caches: Path
    events: EventWriter
    budget: Budget
    # Called with the task id after each checkpoint commit (the orchestrator backs the
    # task branch up to GitHub, throttled; §23.49).
    on_checkpoint: Callable[[str], None] | None = None

    @property
    def run_branch(self) -> str:
        return f"factory/{self.store.run_id}"

    def git_env(self) -> Mapping[str, str]:
        return scrubbed_env(self.sandbox_home, caches=self.caches)


# --- spec excerpt (§8.3) ---------------------------------------------------


def spec_excerpt(spec_text: str, covers: list[str]) -> str:
    """Whole spec if small, else the Goal plus sections/lines that mention the
    task's AC ids (a cheap stand-in for the §8.3 excerpt rule)."""
    if len(spec_text) <= SPEC_EXCERPT_MAX_CHARS or not covers:
        return spec_text[:SPEC_EXCERPT_MAX_CHARS]
    keep: list[str] = []
    for line in spec_text.splitlines():
        if line.startswith("# ") or line.startswith("## Goal") or any(ac in line for ac in covers):
            keep.append(line)
    return "\n".join(keep)[:SPEC_EXCERPT_MAX_CHARS]


# --- worktree ---------------------------------------------------------------


def _branch_exists(repo: Path, branch: str, env: Mapping[str, str]) -> bool:
    proc = run_git(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], env)
    return proc.returncode == 0


def _worktree_on(worktree: Path, branch: str, env: Mapping[str, str]) -> bool:
    """True when ``worktree`` is a git worktree with ``branch`` checked out."""
    if not (worktree / ".git").exists():
        return False
    proc = run_git(worktree, ["rev-parse", "--abbrev-ref", "HEAD"], env)
    return proc.returncode == 0 and proc.stdout.strip() == branch


def _set_aside(worktree: Path) -> None:
    """Move a leftover folder that is not this task's worktree out of the way
    (never delete files that may not be in git)."""
    n = 1
    while (aside := worktree.with_name(f"{worktree.name}.stale-{n}")).exists():
        n += 1
    worktree.rename(aside)


def open_task_worktree(repo: Path, worktree: Path, branch: str, env: Mapping[str, str],
                       *, task_id: str, events: EventWriter | None = None) -> tuple[Path, str, bool]:
    """The worktree for one task. Returns (worktree path, base commit, continued).

    - The task branch exists (a resumed task): continue on it. A leftover worktree
      is reused after committing anything uncommitted in it; a missing one is
      re-added from the branch. The base is where the branch left the run branch.
    - Otherwise: a fresh branch and worktree off the current run-branch HEAD.
    """
    run_git(repo, ["worktree", "prune"], env)
    if _branch_exists(repo, branch, env):
        if _worktree_on(worktree, branch, env):
            checkpoint(worktree, task_id, "saved on resume", env, events)
        else:
            if worktree.exists():
                _set_aside(worktree)
                run_git(repo, ["worktree", "prune"], env)
            worktree.parent.mkdir(parents=True, exist_ok=True)
            run_git(repo, ["worktree", "add", "-q", str(worktree), branch], env)
        if _catch_up(repo, worktree, branch, env, task_id, events):
            base = run_git(repo, ["merge-base", "HEAD", branch], env).stdout.strip()
            link_worktree_deps(repo, worktree)
            return worktree, base, True
    if worktree.exists():
        _set_aside(worktree)
        run_git(repo, ["worktree", "prune"], env)
    base = run_git(repo, ["rev-parse", "HEAD"], env).stdout.strip()
    worktree.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["worktree", "add", "-q", "-b", branch, str(worktree), base], env)
    link_worktree_deps(repo, worktree)
    return worktree, base, False


def _catch_up(repo: Path, worktree: Path, branch: str, env: Mapping[str, str], task_id: str,
              events: EventWriter | None) -> bool:
    """§23.56 A saved task branch made before later tasks merged lacks their code, so
    the gate's baseline (taken after them) fails on it and no builder can fix that.
    Merge the run branch in; on a conflict set the old branch aside (kept) and
    return False so the task starts fresh from the run branch."""
    head = run_git(repo, ["rev-parse", "HEAD"], env).stdout.strip()
    if run_git(repo, ["merge-base", "--is-ancestor", head, branch], env).returncode == 0:
        return True
    merged = run_git(worktree, [*GIT_USER, "merge", "--no-edit", "-q", "--no-verify", "-m",
                                f"checkpoint({task_id}): bring in the run branch", head], env)
    if merged.returncode == 0:
        if events is not None:
            events.emit("commit", task=task_id, detail={"action": "catch_up", "merged": head, "ok": True})
        return True
    run_git(worktree, ["merge", "--abort"], env)
    close_task_worktree(repo, worktree, env)
    n = 1
    while _branch_exists(repo, aside := f"{branch}-stale-{n}", env):
        n += 1
    run_git(repo, ["branch", "-m", branch, aside], env)
    if events is not None:
        events.emit("commit", task=task_id, detail={
            "action": "catch_up", "merged": head, "ok": False, "set_aside": aside,
            "error": " ".join((merged.stdout + merged.stderr).split())[-300:]})
    return False


def has_factory_commits(worktree: Path, base: str, env: Mapping[str, str]) -> bool:
    """Whether ``base`` holds commits this run made (not in the source repo's
    ``origin/*`` refs): only then can an earlier task have done this one (§23.32)."""
    proc = run_git(worktree, ["rev-list", "--count", base, "--not", "--remotes=origin"], env)
    return proc.returncode == 0 and proc.stdout.strip().isdigit() and int(proc.stdout.strip()) > 0


def close_task_worktree(repo: Path, worktree: Path, env: Mapping[str, str]) -> None:
    """Remove the worktree folder only; the branch (with all checkpoints) stays."""
    if worktree.exists():
        run_git(repo, ["worktree", "remove", "--force", str(worktree)], env)
    run_git(repo, ["worktree", "prune"], env)


def checkpoint(worktree: Path, task_id: str, note: str, env: Mapping[str, str],
               events: EventWriter | None = None) -> str | None:
    """Commit everything in the task worktree as ``checkpoint(<task>): <note>``.
    Returns the sha, or None when nothing changed or the commit failed (logged)."""
    try:
        sha = commit_worktree(worktree, f"checkpoint({task_id}): {note}", env)
    except GitError as exc:
        if events is not None:
            events.emit("error", task=task_id, detail={"reason": "checkpoint failed", "error": str(exc)[-500:]})
        return None
    if sha and events is not None:
        events.emit("commit", task=task_id, detail={"commit": sha, "message": note, "checkpoint": True})
    return sha


def _has_changes(worktree: Path, base: str, env: Mapping[str, str]) -> bool:
    """Anything changed since the task's base: uncommitted, or in checkpoints."""
    if run_git(worktree, ["status", "--porcelain"], env).stdout.strip():
        return True
    return bool(run_git(worktree, ["diff", "--name-only", f"{base}..HEAD"], env).stdout.strip())


PROGRESS_MAX_FILES = 40
_STATUS_WORD = {"A": "added", "M": "changed", "D": "deleted", "R": "renamed"}


def progress_note(worktree: Path, base: str, env: Mapping[str, str]) -> str:
    """Files the earlier runs already saved, for the next builder run's feedback.
    Empty when nothing changed since the base."""
    proc = run_git(worktree, ["diff", "--name-status", "--no-renames", f"{base}..HEAD"], env)
    rows: list[str] = []
    for line in proc.stdout.splitlines():
        status, _, path = line.partition("\t")
        word = _STATUS_WORD.get(status[:1], "changed")
        size = ""
        target = worktree / path
        if word != "deleted" and target.is_file():
            try:
                size = f" ({len(target.read_text(encoding='utf-8', errors='replace').splitlines())} lines)"
            except OSError:
                pass
        rows.append(f"- {word} {path}{size}")
    if not rows:
        return ""
    more = f"\n- … and {len(rows) - PROGRESS_MAX_FILES} more" if len(rows) > PROGRESS_MAX_FILES else ""
    return ("Work from your earlier runs is saved and already in the project. Do not write these files "
            "again: read_file one if you need it, change it with edit_file, and write only what is still "
            "missing.\n" + "\n".join(rows[:PROGRESS_MAX_FILES]) + more)


def _with_progress(feedback: str | None, worktree: Path, base: str, env: Mapping[str, str]) -> str | None:
    note = progress_note(worktree, base, env)
    if not note:
        return feedback
    return f"{feedback}\n\n{note}" if feedback else note


# --- the build loop --------------------------------------------------------


def build_task(ctx: BuildContext, task: Task, on_builder_run, prior_runs: int = 0,
               on_review=None) -> TaskResult:
    """Run the Builder → gate loop for one task. ``on_builder_run(result)`` is
    called after every builder agent run so the orchestrator can account tokens
    and update ``builder_runs`` in state.

    ``prior_runs`` is the task's ``builder_runs`` already spent (a resumed task):
    the ``task_max_builder_runs`` budget counts every run across resumes, and run
    numbering (``run-<n>/``, transcripts) continues instead of overwriting.

    ``on_review(result)`` is called after every reviewer run so the orchestrator
    can account its tokens; without it the tokens still count against the run
    budget here. Review rounds are counted from ``review-<n>.json`` on disk, so
    they survive resume."""
    branch = task_branch(ctx.store.run_id, task.id)
    git_env = ctx.git_env()
    worktree, base, continued = open_task_worktree(
        ctx.repo, ctx.store.task_worktree(task.id), branch, git_env, task_id=task.id, events=ctx.events,
    )
    commands = ctx.commands
    new_project_fp: str | None = None  # manifests installed in this worktree (new-project runs)

    def save(note: str) -> None:
        sha = checkpoint(worktree, task.id, note, git_env, ctx.events)
        if sha and ctx.on_checkpoint is not None:
            try:
                ctx.on_checkpoint(task.id)
            except Exception:  # noqa: BLE001 - a backup never stops the builder
                pass

    feedback: str | None = (
        "This task was interrupted earlier and is continuing." if continued else None
    )
    runs = prior_runs
    installed: list[InstalledDependency] = []
    # Packages the orchestrator installed for this task in earlier runs, also before a
    # resume: their manifest and lockfile changes stay allowed (§23.49).
    requested_names: list[str] = _earlier_installs(ctx, task.id)
    max_runs = ctx.config.limits.task_max_builder_runs
    rounds = reviewer_station.prior_rounds(ctx.store, task.id)
    review_kind: str | None = None
    fail_reason: str | None = None

    while runs < max_runs:
        if ctx.budget.exhausted():
            fail_reason = fail_reason or "the run's token or time budget ran out"
            break
        runs += 1
        # Rebuilt each run: an install puts the worktree's new .venv on PATH.
        build_env = scrubbed_env(ctx.sandbox_home, extra=None, caches=ctx.caches, workdir=worktree)
        requests: list[DependencyRequest] = []
        handler = _dependency_handler(ctx, worktree, build_env, installed, requested_names, requests,
                                      task_id=task.id)
        outcome = run_role(
            client=ctx.client, store=ctx.store, config=ctx.config, role="builder",
            model=ctx.config.model_for_role("builder"), output_model=BuilderOutput,
            template_vars={
                "task": task.model_dump_json(indent=2),
                "spec_excerpt": spec_excerpt(ctx.spec_text, task.covers),
                "repo_map": ctx.repo_map_text,
                "feedback": _with_progress(feedback, worktree, base, git_env) or "",
                "runnable": ", ".join(sorted(runnable_names(commands, task.check))),
                "new_project": commands.new_project,
            },
            workdir=worktree, write_base=worktree, env=build_env,
            transcript_ident=task.id, task_id=task.id, max_steps=ctx.config.limits.builder_max_steps,
            commands=commands, task_check=task.check, diff_base=base,
            dependency_handler=handler, events=ctx.events, transcript_start=runs,
            after_write=save,
        )
        save(f"end of builder run {runs}")
        on_builder_run(outcome.result)
        output: BuilderOutput | None = outcome.output  # type: ignore[assignment]
        _write_report(ctx.store, task.id, runs, output, requests)

        if output is None:
            feedback = _run_failed_note(outcome.result.status)
            continue
        if output.status == "blocked":
            feedback = f"You marked the task blocked: {output.notes}. If it is actually doable, make the change."
            continue
        if not _has_changes(worktree, base, git_env):
            earlier_work = has_factory_commits(worktree, base, git_env)
            if output.status == "done" and earlier_work:  # §23.32: an earlier task may have done this one
                gate = _run_gate(ctx, task, worktree, base, build_env, requested_names, installed, commands)
                atomic_write_json(ctx.store.task_gate_json(task.id, runs), gate)
                if gate.passed:
                    close_task_worktree(ctx.repo, worktree, git_env)
                    return TaskResult("satisfied", runs, branch=branch, commit=None, gate=gate,
                                      reason=SATISFIED_REASON)
                feedback = ("You changed no files, but this task's check does not pass on the current code, "
                            "so it is not done yet. Implement it by editing files, then finish.\n"
                            + (gate.feedback_for_builder or ""))
                continue
            feedback = "No changes were detected in the worktree. Implement the task by editing files, then finish."
            continue

        if commands.new_project:
            prepared = prepare_worktree(
                worktree, ctx.repo, base, commands, installed=new_project_fp,
                install_env=scrubbed_env(ctx.sandbox_home, caches=ctx.caches), git_env=git_env,
                timeout=ctx.config.limits.command_timeout_seconds, events=ctx.events, task_id=task.id,
            )
            commands, new_project_fp = prepared.commands, prepared.fingerprint
            if prepared.problem:
                atomic_write_json(ctx.store.task_gate_json(task.id, runs), _setup_failed(prepared.problem))
                feedback = prepared.problem
                continue
            build_env = scrubbed_env(ctx.sandbox_home, extra=None, caches=ctx.caches, workdir=worktree)

        gate = _run_gate(ctx, task, worktree, base, build_env, requested_names, installed, commands)
        atomic_write_json(ctx.store.task_gate_json(task.id, runs), gate)
        if not gate.passed:
            feedback = gate.feedback_for_builder or "The task gate failed; fix the reported problems."
            continue
        step = _review_step(ctx, task, gate, worktree, base, build_env, rounds, on_review)
        rounds, review_kind = step.rounds, step.kind
        if step.kind == "changes":
            feedback = step.feedback
            continue
        if step.kind in ("unavailable", "rounds_exhausted"):
            fail_reason = step.feedback
            break
        head = run_git(worktree, ["rev-parse", "HEAD"], git_env).stdout.strip()
        return TaskResult("approved", runs, branch=branch, commit=head or None,
                          gate=gate, dependencies_installed=installed,
                          review=review_kind, review_rounds=rounds)

    if fail_reason is None and feedback:  # §23.31: say what actually stopped it
        fail_reason = f"last problem after {runs} builder run(s): {feedback.strip()}"[:FAIL_REASON_MAX_CHARS]
    # Everything is committed (checkpoint after each run); keep the branch.
    save("task stopped")
    head = run_git(worktree, ["rev-parse", "HEAD"], git_env).stdout.strip()
    close_task_worktree(ctx.repo, worktree, git_env)
    return TaskResult("failed", runs, branch=branch, commit=head or None,
                      dependencies_installed=installed, review=review_kind,
                      review_rounds=rounds, reason=fail_reason)


@dataclass
class _ReviewStep:
    kind: str  # "approved" | "skipped" | "changes" | "unavailable" | "rounds_exhausted"
    rounds: int
    feedback: str = ""


def _review_step(ctx: BuildContext, task: Task, gate: GateResult, worktree: Path, base: str,
                 env: Mapping[str, str], rounds: int, on_review) -> _ReviewStep:
    """The post-gate, pre-merge review seam (§12). Never approves silently: a
    skipped or rounds-exhausted review is recorded in decisions.md as such."""
    who = f"review/{task.id}"
    max_rounds = ctx.config.limits.review_max_rounds
    if max_rounds == 0:
        append_decision(ctx.store, who, "review skipped; gate pass accepted without review",
                        "limits.review_max_rounds is 0")
        return _ReviewStep("skipped", rounds)
    if rounds >= max_rounds:
        # Rounds used up: only a readable, approving last review can approve. A
        # last "changes" verdict, or a missing/unreadable review, fails closed.
        last = read_review(ctx.store, task.id, rounds)
        if last is not None and last.verdict == "approve":
            append_decision(ctx.store, who, f"approved by review round {rounds}",
                            "the last review approved; minor notes: " + reviewer_station.notes_text(last))
            return _ReviewStep("approved", rounds)
        if last is not None and ctx.config.limits.review_exhausted == "approve_with_notes":
            # AC-7.3: after the review rounds, a passing gate is enough; the open review
            # issues are logged as known follow-ups (decisions.md, FACTORY.md). The final
            # gate and QA still check the whole app (§23.50).
            open_issues = "; ".join(f"{i.file or ''}:{i.line or ''} {i.message[:160]}"
                                    for i in last.issues if i.severity == "blocking")
            append_decision(ctx.store, who, f"approved with notes after {rounds} review rounds (gate passed)",
                            "open review issues, logged as follow-ups: " + (open_issues or "none")[:1500])
            return _ReviewStep("approved", rounds)
        why = ("the last review asked for changes" if last is not None
               else f"review-{rounds}.json is missing or unreadable")
        reason = f"review rounds exhausted ({rounds}/{max_rounds}) without approval: {why}"
        append_decision(ctx.store, who, "task not approved (fail closed)", reason)
        return _ReviewStep("rounds_exhausted", rounds, reason)
    # A task whose gate passed still gets its review when the budget has run out: the
    # work is done, and failing it unreviewed would throw it away (§23.38). Review is
    # bounded by review_max_rounds; a new builder run still needs budget.
    rounds += 1
    run = reviewer_station.run_review(
        client=ctx.client, store=ctx.store, config=ctx.config, task=task,
        spec_excerpt=spec_excerpt(ctx.spec_text, task.covers), repo_map=ctx.repo_map_text,
        gate=gate, worktree=worktree, base=base, env=env, events=ctx.events, round_no=rounds,
    )
    if on_review is not None:
        on_review(run.outcome.result)
    else:
        ctx.budget.add_tokens(run.outcome.result.tokens_in, run.outcome.result.tokens_out)
    if run.review is None:
        return _review_unavailable(ctx, who, rounds - 1,
                                   f"the reviewer returned no valid review ({run.outcome.result.status})")
    if run.review.verdict == "changes":
        return _ReviewStep("changes", rounds, reviewer_station.feedback_for_builder(run.review))
    append_decision(ctx.store, who, f"approved by review round {rounds}",
                    "minor notes: " + reviewer_station.notes_text(run.review))
    return _ReviewStep("approved", rounds)


def _review_unavailable(ctx: BuildContext, who: str, rounds: int, why: str) -> _ReviewStep:
    reason = f"required review could not run: {why}"
    append_decision(ctx.store, who, "task not approved (fail closed)", reason)
    return _ReviewStep("unavailable", rounds, reason)


def read_review(store: RunStore, task_id: str, n: int) -> Review | None:
    return read_model_or_none(store.review_json(task_id, n), Review) if n else None


def _setup_failed(problem: str) -> GateResult:
    """gate.json for a new-project run whose work cannot be checked yet."""
    return GateResult(passed=False, checks=[GateCheck(name="setup", passed=False, output_tail=problem)],
                      feedback_for_builder=problem)


def _run_gate(ctx: BuildContext, task: Task, worktree: Path, base: str,
              build_env: Mapping[str, str], requested: list[str],
              installed: list[InstalledDependency], commands: Commands) -> GateResult:
    gate_ctx = GateContext(
        workdir=worktree, base=base, commands=commands, baseline=ctx.baseline,
        new_project=commands.new_project,
        env=build_env, task_check=task.check,
        timeout_s=ctx.config.limits.command_timeout_seconds,
        max_lines=ctx.config.limits.tool_output_max_lines,
        dependencies_requested=list(requested),
        dependencies_installed=list(installed),
        events=ctx.events,
    )
    return run_task_gate(gate_ctx, f"builder({task.id}): {task.title} [run after build]")


def _write_report(store: RunStore, task_id: str, run: int, output: BuilderOutput | None,
                  requests: list[DependencyRequest]) -> None:
    if output is None:
        report = BuilderReport(status="blocked", summary="(no valid builder output)",
                               notes="the builder did not return a valid finish", dependencies_requested=requests)
    else:
        report = BuilderReport(**output.model_dump(), dependencies_requested=requests)
    atomic_write_json(store.builder_report_json(task_id, run), report)


def _run_failed_note(status: str) -> str:
    if status == "budget_exceeded":
        return "Your previous run ran out of steps. Make a smaller, focused change and finish sooner."
    if status == "invalid_output":
        return "Your previous finish did not match the required schema. Make the change and finish correctly."
    return "Your previous run did not finish. Make the change and call finish."


# --- request_dependency handler (§10.5) ------------------------------------


def _earlier_installs(ctx: BuildContext, task_id: str) -> list[str]:
    """Names installed by ``request_dependency`` for ``task_id`` in earlier builder runs."""
    from factory.events import read_events

    try:
        events = read_events(ctx.store.events_jsonl)
    except Exception:  # noqa: BLE001
        return []
    return sorted({str(e.detail.get("name")) for e in events
                   if e.type == "dependency" and e.task == task_id and e.detail.get("action") == "request"
                   and e.detail.get("installed") and e.detail.get("name")})


def _dependency_handler(ctx: BuildContext, worktree: Path, env: Mapping[str, str],
                        installed: list[InstalledDependency], requested_names: list[str],
                        requests: list[DependencyRequest], task_id: str | None = None):
    """A conservative ``request_dependency`` handler. It records the request and,
    for JS/Python repos, attempts the ecosystem add command in the worktree. A
    failed or unsupported install is reported back to the Builder as text (the
    Builder then works without it or marks the task blocked). The copy-before-add
    of shared dependency links and the Reviewer's removal path are M6/M5 refinements.
    """
    from factory.stations.dependencies import install_requested

    def handler(name: str, version: str | None, reason: str, folder: str | None = None) -> str:
        message, ok = install_requested(ctx, worktree, env, name, version, folder=folder)
        requests.append(DependencyRequest(name=name, version=version, installed=ok))
        if ok:
            requested_names.append(name)
            installed.append(InstalledDependency(name=name, version=version))
        if ctx.events is not None:
            ctx.events.emit("dependency", task=task_id, detail={
                "action": "request", "name": name, "version": version,
                "installed": ok, "reason": reason,
            })
        return message

    return handler
