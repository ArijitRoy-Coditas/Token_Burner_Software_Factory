"""Builder station and the per-task build loop (SPEC §12, §5.1 station 6).

For one task: create its worktree off the current run-branch HEAD, then loop the
Builder agent → task gate (commit-before-gate, §11.1). A gate pass makes the task
``approved`` (the Reviewer is wired in M6; until then a gate pass is accepted). A
gate fail re-runs the Builder with ``feedback_for_builder``. A builder run that
makes no change, is ``blocked``, or ends without a valid finish counts as a run
with a corrective note. After ``task_max_builder_runs`` runs the task is
``failed`` (§5.3). Agents never call git — worktrees and commits are factory code.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from factory.budgets import Budget
from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.install import unlink_dependency_dirs
from factory.gates.task_gate import GateContext, run_task_gate
from factory.llm.client import LLMClient
from factory.models import (
    Baseline,
    BuilderOutput,
    BuilderReport,
    Commands,
    DependencyRequest,
    GateResult,
    InstalledDependency,
    Task,
)
from factory.runstore import RunStore, atomic_write_json
from factory.sandbox.env import scrubbed_env
from factory.stations.agents import run_role
from factory.stations.baseline import link_worktree_deps

SPEC_EXCERPT_MAX_CHARS = 12000  # ~3,000 tokens (§8.3)


def task_branch(run_id: str, task_id: str) -> str:
    """Task branch name. SPEC §12 writes ``factory/<run_id>/<task_id>``, but that
    collides with the run branch ``factory/<run_id>`` as a git ref (a ref file and a
    ref directory of the same name cannot coexist). We use a sibling name instead
    (§23.6)."""
    return f"factory/{run_id}-{task_id}"


@dataclass
class TaskResult:
    status: str  # "approved" | "failed"
    builder_runs: int
    branch: str | None = None
    commit: str | None = None  # last task-branch commit (the trail)
    gate: GateResult | None = None
    dependencies_installed: list[InstalledDependency] = field(default_factory=list)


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


# --- worktree --------------------------------------------------------------


def _remove_worktree(repo: Path, worktree: Path, branch: str, env: Mapping[str, str]) -> None:
    if worktree.exists():
        unlink_dependency_dirs(worktree)
        run_git(repo, ["worktree", "remove", "--force", str(worktree)], env)
    run_git(repo, ["worktree", "prune"], env)
    run_git(repo, ["branch", "-D", branch], env)


def create_task_worktree(ctx: BuildContext, task_id: str, branch: str) -> tuple[Path, str]:
    """Fresh worktree for ``task_id`` off the current run-branch HEAD. Returns
    (worktree path, base commit)."""
    env = ctx.git_env()
    worktree = ctx.store.task_worktree(task_id)
    _remove_worktree(ctx.repo, worktree, branch, env)
    base = run_git(ctx.repo, ["rev-parse", "HEAD"], env).stdout.strip()
    worktree.parent.mkdir(parents=True, exist_ok=True)
    run_git(ctx.repo, ["worktree", "add", "-q", "-b", branch, str(worktree), base], env)
    link_worktree_deps(ctx.repo, worktree)
    return worktree, base


def _has_changes(worktree: Path, env: Mapping[str, str]) -> bool:
    proc = run_git(worktree, ["status", "--porcelain"], env)
    return bool(proc.stdout.strip())


# --- the build loop --------------------------------------------------------


def build_task(ctx: BuildContext, task: Task, on_builder_run, prior_runs: int = 0) -> TaskResult:
    """Run the Builder → gate loop for one task. ``on_builder_run(result)`` is
    called after every builder agent run so the orchestrator can account tokens
    and update ``builder_runs`` in state.

    ``prior_runs`` is the task's ``builder_runs`` already spent (a resumed task):
    the ``task_max_builder_runs`` budget counts every run across resumes, and run
    numbering (``run-<n>/``, transcripts) continues instead of overwriting."""
    branch = task_branch(ctx.store.run_id, task.id)
    git_env = ctx.git_env()
    worktree, base = create_task_worktree(ctx, task.id, branch)
    build_env = scrubbed_env(
        ctx.sandbox_home, extra=None, caches=ctx.caches, workdir=worktree
    )

    feedback: str | None = None
    runs = prior_runs
    installed: list[InstalledDependency] = []
    requested_names: list[str] = []
    max_runs = ctx.config.limits.task_max_builder_runs

    while runs < max_runs:
        if ctx.budget.exhausted():
            break
        runs += 1
        requests: list[DependencyRequest] = []
        handler = _dependency_handler(ctx, worktree, build_env, installed, requested_names, requests)
        outcome = run_role(
            client=ctx.client, store=ctx.store, config=ctx.config, role="builder",
            model=ctx.config.model_for_role("builder"), output_model=BuilderOutput,
            template_vars={
                "task": task.model_dump_json(indent=2),
                "spec_excerpt": spec_excerpt(ctx.spec_text, task.covers),
                "repo_map": ctx.repo_map_text,
                "feedback": feedback or "",
            },
            workdir=worktree, write_base=worktree, env=build_env,
            transcript_ident=task.id, task_id=task.id, max_steps=ctx.config.limits.builder_max_steps,
            commands=ctx.commands, task_check=task.check, diff_base=base,
            dependency_handler=handler, events=ctx.events, transcript_start=runs,
        )
        on_builder_run(outcome.result)
        output: BuilderOutput | None = outcome.output  # type: ignore[assignment]
        _write_report(ctx.store, task.id, runs, output, requests)

        if output is None:
            feedback = _run_failed_note(outcome.result.status)
            continue
        if output.status == "blocked":
            feedback = f"You marked the task blocked: {output.notes}. If it is actually doable, make the change."
            continue
        if not _has_changes(worktree, git_env):
            feedback = "No changes were detected in the worktree. Implement the task by editing files, then finish."
            continue

        gate = _run_gate(ctx, task, worktree, base, build_env, requested_names, installed)
        atomic_write_json(ctx.store.task_gate_json(task.id, runs), gate)
        if gate.passed:
            head = run_git(worktree, ["rev-parse", "HEAD"], git_env).stdout.strip()
            return TaskResult("approved", runs, branch=branch, commit=head or None,
                              gate=gate, dependencies_installed=installed)
        feedback = gate.feedback_for_builder or "The task gate failed; fix the reported problems."

    _remove_worktree(ctx.repo, worktree, branch, git_env)
    return TaskResult("failed", runs, dependencies_installed=installed)


def _run_gate(ctx: BuildContext, task: Task, worktree: Path, base: str,
              build_env: Mapping[str, str], requested: list[str],
              installed: list[InstalledDependency]) -> GateResult:
    gate_ctx = GateContext(
        workdir=worktree, base=base, commands=ctx.commands, baseline=ctx.baseline,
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


def _dependency_handler(ctx: BuildContext, worktree: Path, env: Mapping[str, str],
                        installed: list[InstalledDependency], requested_names: list[str],
                        requests: list[DependencyRequest]):
    """A conservative ``request_dependency`` handler. It records the request and,
    for JS/Python repos, attempts the ecosystem add command in the worktree. A
    failed or unsupported install is reported back to the Builder as text (the
    Builder then works without it or marks the task blocked). The copy-before-add
    of shared dependency links and the Reviewer's removal path are M6/M5 refinements.
    """
    from factory.stations.dependencies import install_requested

    def handler(name: str, version: str | None, reason: str) -> str:
        message, ok = install_requested(ctx, worktree, env, name, version)
        requests.append(DependencyRequest(name=name, version=version, installed=ok))
        if ok:
            requested_names.append(name)
            installed.append(InstalledDependency(name=name, version=version))
        if ctx.events is not None:
            ctx.events.emit("dependency", task=None, detail={
                "action": "request", "name": name, "version": version,
                "installed": ok, "reason": reason,
            })
        return message

    return handler
