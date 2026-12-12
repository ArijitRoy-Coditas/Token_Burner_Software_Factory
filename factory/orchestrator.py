"""Run orchestrator: the SPEC §5.3 state machine.

A single loop: load state → pick the next action → run it → save state → write an
event. **Only this thread writes ``state.json``** (§5.3). For M4 the pipeline is
the thin end-to-end slice — preflight, intake, mapper, baseline, analyst, planner,
the build loop (builder → task gate → merge) and the summary — run sequentially
(``max_parallel_agents: 1``). The Tester track, final gate, Reviewer, Fixer and
ship/CI loop arrive in M5/M6/M10; their phases are left out of the M4 sequence.

Resume (§5.3): a station is skipped when its output files exist and validate;
``running`` tasks reset to ``pending`` (fresh worktree, builder runs already spent
still count), ``approved`` tasks merge next (idempotently). Run tokens carry over
from ``state.json``. The run is resumable after a kill or a graceful ``STOP``; an
exception inside a station ends the run as ``failed`` with a summary (§20).
"""

import json
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from factory import bugs as bugbook
from factory.budgets import Budget
from factory.config import FactoryConfig
from factory.engines.base import AgentResult
from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.llm.client import LLMClient, ModelUnavailable
from factory.models import (
    Acceptance,
    Baseline,
    Clarifications,
    GitHubSource,
    Commands,
    FinalGateResult,
    FixerOutput,
    GateCheck,
    GateResult,
    HiddenTestManifest,
    Plan,
    QAReport,
    RunState,
    Task,
    TaskState,
)
from factory.questions import STOP_NOW, announce_questions, escalation_question, find_question, \
    post_question, wait_for_answers
from factory.questions import ask as ask_question
from factory.reporting.report import write_report
from factory.reporting.summary import append_decision, write_summary
from factory.runstore import RunStore, atomic_write_json, lock_run, read_model_or_none
from factory.sandbox.env import apply_project_env, scrubbed_env
from factory.stations import analyst as analyst_station
from factory.stations import baseline as baseline_station
from factory.stations import builder as builder_station
from factory.stations import fixer as fixer_station
from factory.stations import intake as intake_station
from factory.stations import integrate as integrate_station
from factory.stations import mapper as mapper_station
from factory.stations import new_project as new_project_station
from factory.stations import planner as planner_station
from factory.stations import preflight as preflight_station
from factory.stations import bug_triage
from factory.stations import qa as qa_station
from factory.stations import recheck as recheck_station
from factory.stations import tester as tester_station
from factory.stations.builder import BuildContext
from factory.stations.intake import ticket_problem
from factory.vcs.local import LocalVCS

INPUTS_FILE = "inputs.json"
MODEL_RETRY_SECONDS = 120  # §16 (a) "keep waiting": retry every 2 minutes …
MODEL_WAIT_SECONDS = 15 * 60  # … for up to 15 minutes

_PHASE_STATION = {
    "preflight": "preflight", "intake": "intake", "mapping": "mapper",
    "analysing": "analyst", "planning": "planner", "building": "build",
}


# Final-gate rows that may fail in a partial run: only the hidden acceptance tests.
# Build, existing tests, ratchet, task checks, secrets and standards must pass.
PARTIAL_ALLOWED_FAILURES = frozenset({"hidden_tests", "qa"})


def add_row(result: "FinalGateResult", row: "GateCheck", qa: list) -> "FinalGateResult":
    """``result`` with one more row (and the QA verdicts), ``passed`` recomputed."""
    checks = [*result.checks, row]
    return _recompute(result.model_copy(update={"checks": checks, "qa": qa or result.qa}))


def with_advisory(result: "FinalGateResult", names: list[str]) -> "FinalGateResult":
    """Mark rows as advisory: reported, but not deciding ``passed`` (§23.30)."""
    return _recompute(result.model_copy(update={"advisory": sorted(set(result.advisory) | set(names))}))


def _recompute(result: "FinalGateResult") -> "FinalGateResult":
    from factory.gates.task_gate import gate_feedback

    deciding = [c for c in result.checks if c.name not in result.advisory]
    passed = all(c.passed for c in deciding)
    return result.model_copy(update={"passed": passed,
                                     "feedback_for_builder": "" if passed else gate_feedback(deciding)})


def done_pr_body(state: "RunState", acceptance: "Acceptance") -> str:
    """The PR body of a finished run: what was built and how it was checked (§13)."""
    merged = [t for t in state.tasks if t.status == "merged"]
    lines = [f"Built by the software factory, run `{state.run_id}`. Every task passed its gate and review; "
             "the merged branch passed the final gate.", "", "Tasks (one commit each):"]
    lines += [f"- {t.id} {t.title}" for t in merged] or ["- none"]
    lines += ["", "Acceptance criteria:"]
    lines += [f"- {c.id}: {c.statement}" for c in acceptance.criteria]
    tests = state.tests
    lines += ["", f"Tests: {tests.baseline_passing} passing before, {tests.passing} of {tests.total} after."]
    return "\n".join(lines) + "\n"


def partial_pr_body(state: "RunState", result: "FinalGateResult", rechecks: list, reason: str,
                    bugs: list | None = None) -> str:
    """An honest PR body for a partial run: what passed, what did not, what was disputed."""
    merged = [t for t in state.tasks if t.status == "merged"]
    incomplete = [t for t in state.tasks if t.status != "merged"]
    passing = sum(r.passed for r in result.hidden_tests)
    lines = ["**Partial delivery: not every check passed.**", "",
             f"- Hidden acceptance tests: {passing} of {len(result.hidden_tests)} passing",
             "- Build, existing tests, ratchet, task checks and secret scan: "
             + ("passed" if all(c.passed for c in result.checks if c.name != "hidden_tests") else "see report"),
             "- Merged tasks: " + (", ".join(f"{t.id} {t.title}" for t in merged) or "none")]
    if incomplete:
        lines.append("- Not completed: " + ", ".join(f"{t.id} {t.title} ({t.status})" for t in incomplete))
    failing = [r for r in result.hidden_tests if not r.passed]
    if failing:
        lines += ["", "Failing hidden tests:"]
        lines += [f"- {r.name} ({', '.join(r.covers) or 'no AC'})" for r in failing[:20]]
    if result.qa:
        lines += ["", "QA agent (black-box, per acceptance criterion):"]
        lines += [f"- {r.id} {r.verdict}: expected {r.expected[:120]}"
                  + (f"; observed {r.observed[:120]}" if r.observed else "") for r in result.qa]
    if result.advisory:
        lines += ["", "Advisory checks (reported, not deciding): " + ", ".join(result.advisory)]
    if bugs:
        lines += ["", "Bugs:"]
        lines += [f"- {b.id} ({b.criterion}) {b.status}: expected {b.expected[:100]}; actual {b.actual[:100]}"
                  for b in bugs]
    if rechecks:
        lines += ["", "Disputed hidden tests re-checked by the Tester against the spec:"]
        lines += [f"- {r.target_path}: {r.decision} ({r.reason[:200]})" for r in rechecks]
    lines += ["", f"Reason: {reason[:500]}"]
    return "\n".join(lines)


RECHECKABLE = ("failed", "partial")


class RecheckRefused(Exception):
    """A re-check that cannot run (wrong phase, build not finished, no branch)."""


class RunFailed(Exception):
    """The run cannot continue (e.g. preflight failed, an agent station failed)."""


@dataclass
class _Inputs:
    repo_source: str
    ticket_path: str
    github: GitHubSource | None = None  # the source clone came from `setup-repo` (§13, §23.46)


class Orchestrator:
    """Drives one run from preflight to summary (SPEC §5.3)."""

    def __init__(self, config: FactoryConfig, store: RunStore, client: LLMClient):
        self.config = config
        self.store = store
        self.client = client
        self.events = EventWriter(store.events_jsonl, store.run_id)
        self.skip_doctor = False
        self.state = store.load_state()
        self.budget = self._fresh_budget()
        self.sandbox_home = store.sandbox_home
        self.caches = config.home_path() / "caches"
        apply_project_env(config)  # DATABASE_URL etc. for the project's tests and app (§23.47)
        self.inputs = self._load_inputs()
        self.vcs = self._make_vcs()
        self._plan_tasks: dict[str, Task] = {}
        # injectable for tests: the escalation wait (§16 a) and question polling
        self.sleep = time.sleep
        self._lock: IO[str] | None = None  # the run lock while working on the run
        self.now = lambda: datetime.now(timezone.utc)
        self.models_back = self._any_model_answers

    # --- construction helpers ----------------------------------------------

    @classmethod
    def start(
        cls, config: FactoryConfig, client: LLMClient, *, ticket_path: Path, repo_source: Path,
        skip_doctor: bool = False, now: datetime | None = None,
    ) -> "Orchestrator":
        """Create a fresh run (reserve run_id, write initial state) and return it."""
        now = now or datetime.now(timezone.utc)
        title = intake_station.ticket_title(Path(ticket_path).read_text(encoding="utf-8"))
        store = RunStore.create(config.home_path(), title)
        store.save_state(RunState(
            run_id=store.run_id, team=config.team, phase="preflight",
            started_at=now, updated_at=now,
        ))
        from factory.vcs.github import read_marker

        github = read_marker(Path(repo_source).resolve())
        (store.run_dir / INPUTS_FILE).write_text(
            json.dumps({"repo_source": str(Path(repo_source).resolve()), "ticket_path": str(Path(ticket_path).resolve()),
                        "github": json.loads(github.model_dump_json()) if github else None}),
            encoding="utf-8",
        )
        orch = cls(config, store, client)
        orch.skip_doctor = skip_doctor
        return orch

    @classmethod
    def resume(cls, config: FactoryConfig, client: LLMClient, run_id: str,
               skip_doctor: bool = False) -> "Orchestrator":
        store = RunStore.open(config.home_path(), run_id)
        lock = lock_run(store)  # RunBusy if a process is still working on it: never two at once
        Path(store.stop_file).unlink(missing_ok=True)
        orch = cls(config, store, client)
        orch._lock = lock
        orch.skip_doctor = skip_doctor
        orch._resume_tasks()
        # marks the restart so the run report leaves out the stopped/killed gap (§6.14)
        orch.events.emit("phase_change", station=orch.state.station,
                         detail={"phase": orch.state.phase, "reason": "resumed"})
        return orch

    @classmethod
    def recheck(cls, config: FactoryConfig, client: LLMClient, run_id: str,
                skip_doctor: bool = True) -> "Orchestrator":
        """Re-run the final checks of a finished build (§23.38), without planning or
        building again: the final gate and QA run on the existing run branch with the
        current factory and config, then the usual bug and fix cycles follow. Tasks
        that failed only because the budget ran out get their remaining builder runs.
        Refused (RecheckRefused) unless the run ended failed or partial after building."""
        store = RunStore.open(config.home_path(), run_id)
        lock = lock_run(store)
        try:
            Path(store.stop_file).unlink(missing_ok=True)
            orch = cls(config, store, client)
            orch._lock = lock
            orch.skip_doctor = skip_doctor
            orch._prepare_recheck()
        except BaseException:
            lock.close()
            raise
        return orch

    def _prepare_recheck(self) -> None:
        state = self.state
        if state.phase not in RECHECKABLE:
            raise RecheckRefused(f"run {state.run_id} is {state.phase}; a re-check needs a run that ended "
                                 "failed or partial (resume a stopped run instead)")
        if not state.tasks or any(t.status not in ("merged", "failed", "skipped") for t in state.tasks):
            raise RecheckRefused(f"run {state.run_id} did not finish building; there is nothing to re-check")
        if run_git(self.store.repo_dir, ["rev-parse", "--verify", "-q", self.vcs.run_branch],
                   self._git_env()).returncode != 0:
            raise RecheckRefused(f"run {state.run_id} has no run branch to check")
        self._load_plan()
        retried = []
        for ts in state.tasks:  # a budget stop is not a task failure: give back its remaining runs
            if ts.status == "failed" and ts.reason and "budget" in ts.reason \
                    and ts.builder_runs < self.config.limits.task_max_builder_runs:
                ts.status, ts.reason = "pending", None
                retried.append(ts.id)
        if retried:
            for ts in state.tasks:
                if ts.status == "skipped":
                    ts.status, ts.reason = "pending", None
        before = state.phase
        state.rechecks += 1
        state.budget_tokens_base = state.tokens.in_ + state.tokens.out
        state.budget_started_at = self.now()
        state.final_gate_cycles = 0
        state.stuck_on = None
        state.budget_note = None
        state.current_task = None
        self.budget = self._fresh_budget()
        append_decision(self.store, "operator", f"re-check {state.rechecks} requested (was {before})",
                        "re-run the final gate and QA on the existing branch with a fresh budget"
                        + (f"; retrying {', '.join(retried)}, stopped only by the budget" if retried else ""))
        self.events.emit("phase_change", station="build",
                         detail={"from": before, "to": "building", "reason": "re-check"})
        state.phase = "building"
        state.station = _PHASE_STATION.get("building")
        self._save()

    def _load_inputs(self) -> _Inputs:
        path = self.store.run_dir / INPUTS_FILE
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            github = GitHubSource.model_validate(data["github"]) if data.get("github") else None
            return _Inputs(data["repo_source"], data["ticket_path"], github)
        # fall back to the clone's origin (git clone --local sets it to the source)
        origin = run_git(self.store.repo_dir, ["remote", "get-url", "origin"], self._git_env())
        return _Inputs(origin.stdout.strip(), str(self.store.ticket_md))

    def _git_env(self) -> Mapping[str, str]:
        return scrubbed_env(self.sandbox_home, caches=self.caches)

    def _make_vcs(self) -> LocalVCS:
        """LocalVCS, or GitHubVCS when the source clone came from `setup-repo` (§13)."""
        if self.inputs.github is None:
            return LocalVCS(self.store.run_id, self.store.repo_dir, self._git_env(), events=self.events,
                            source=self.inputs.repo_source)
        from factory.vcs.github import GitHubVCS

        vcs = GitHubVCS(self.store.run_id, self.store.repo_dir, self._git_env(), events=self.events,
                        source=self.inputs.repo_source, github=self.inputs.github, config=self.config.github)
        vcs.trail = self._build_trail
        return vcs

    def _build_trail(self) -> Path | None:
        """factory-logs/ and FACTORY.md for the published branch (§23.49). Never fails a run."""
        from factory.reporting.trail import build_trail
        from factory.stations.agents import PROMPTS_DIR

        try:
            self._write_report()
            return build_trail(self.store, PROMPTS_DIR)
        except Exception as exc:  # noqa: BLE001
            self.events.emit("error", station=self.state.station, detail={"reason": f"trail not built: {exc}"})
            return None

    def _publish_final(self) -> None:
        """At the end of a run: push once more, so the published trail has the final summary."""
        if getattr(self.vcs, "trail", None) is None:
            return
        try:
            self.vcs.push(self.vcs.run_branch)
        except Exception as exc:  # noqa: BLE001
            self.events.emit("error", station=self.state.station, detail={"reason": f"final push failed: {exc}"})

    # --- main loop ----------------------------------------------------------

    def run(self) -> str:
        """Advance the run to a terminal phase (``done``/``failed``/``stopped``).
        Returns that phase. Holds the run lock throughout (``RunBusy`` if taken)."""
        if self._lock is None:
            self._lock = lock_run(self.store)
        try:
            return self._run_phases()
        finally:
            self._lock.close()
            self._lock = None

    def _run_phases(self) -> str:
        self.budget.start(self._elapsed_seconds())
        handlers = {
            "preflight": self._preflight, "intake": self._intake, "mapping": self._mapping,
            "analysing": self._analysing, "planning": self._planning, "building": self._building,
        }
        while True:
            phase = self.state.phase
            if phase in ("done", "partial", "failed", "stopped"):
                return phase
            if self._stop_requested():
                return self._graceful_stop()
            try:
                handlers[phase]()
            except ModelUnavailable as exc:
                outcome = self._escalate_models_down(exc)
                if outcome is not None:
                    return outcome
            except RunFailed as exc:
                self._fail(str(exc))
                return "failed"
            except Exception as exc:  # noqa: BLE001 - any station error ends the run cleanly (§20)
                # KeyboardInterrupt/SystemExit are not caught: a kill stays resumable.
                self._fail(f"{type(exc).__name__} in {phase}: {exc}",
                           trace=traceback.format_exc(limit=8))
                return "failed"

    def _elapsed_seconds(self) -> float:
        delta = datetime.now(timezone.utc) - (self.state.budget_started_at or self.state.started_at)
        return max(0.0, delta.total_seconds())

    def _fresh_budget(self) -> Budget:
        """Tokens spent before a resume still count against run_max_tokens (§10.6),
        except those spent before the latest re-check (§23.38)."""
        budget = Budget(self.config.limits.run_max_tokens, self.config.limits.run_max_minutes)
        spent = self.state.tokens.in_ + self.state.tokens.out - self.state.budget_tokens_base
        budget.add_tokens(max(spent, 0), 0)
        return budget

    # --- phase handlers -----------------------------------------------------

    def _preflight(self) -> None:
        if not self.skip_doctor:
            checks = preflight_station.run_doctor(self.config, self.client, repo=None, github=self.inputs.github)
            source = Path(self.inputs.repo_source)
            if source.is_dir():  # fail fast on an unreachable database, before any model call
                checks += preflight_station.check_project_env(self.config, source)
            failed = [c for c in checks if c.status == "fail"]
            if failed:
                raise RunFailed("preflight failed: " + "; ".join(f"{c.name}: {c.detail}" for c in failed))
        self._advance("intake")

    def _intake(self) -> None:
        intake_station.run_intake(
            self.store, ticket_path=Path(self.inputs.ticket_path),
            repo_source=self.inputs.repo_source, vcs=self.vcs,
        )
        self._advance("mapping")

    def _mapping(self) -> None:
        repo = self.store.repo_dir
        if not self._mapper_done():
            outcome = mapper_station.run_mapper(
                self.client, self.store, self.config, repo=repo,
                env=self._git_env(), events=self.events,
            )
            self._account(outcome.result)
            if not outcome.ok:
                raise RunFailed(f"mapper failed: {outcome.result.error}")
        if read_model_or_none(self.store.baseline_json, Baseline) is None:
            commands = self._commands()
            baseline = baseline_station.run_baseline(
                self.store, self.config, repo=repo, commands=commands,
                install_env=scrubbed_env(self.sandbox_home, caches=self.caches),
                test_env=scrubbed_env(self.sandbox_home, caches=self.caches, workdir=repo),
                events=self.events,
            )
            self.state.tests.baseline_passing = len(baseline.passing_tests)
            self.state.tests.passing = len(baseline.passing_tests)
            self.state.tests.total = len(baseline.all_tests)
            self._save()
        self._advance("analysing")

    def _analysing(self) -> None:
        if not self._analyst_done():
            outcome = analyst_station.run_analyst(
                self.client, self.store, self.config, repo=self.store.repo_dir,
                ticket_text=Path(self.store.ticket_md).read_text(encoding="utf-8"),
                repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
                env=self._git_env(), events=self.events,
            )
            self._account(outcome.result)
            if not outcome.ok:
                raise RunFailed(f"analyst failed: {outcome.result.error}")
        self._clarify()
        self._advance("planning")

    def _planning(self) -> None:
        self._ensure_hidden_tests()
        if read_model_or_none(self.store.plan_json, Plan) is None:
            acceptance = self._acceptance()
            outcome = planner_station.run_planner(
                self.client, self.store, self.config, repo=self.store.repo_dir,
                spec_text=Path(self.store.spec_md).read_text(encoding="utf-8"),
                acceptance=acceptance,
                acceptance_text=Path(self.store.acceptance_json).read_text(encoding="utf-8"),
                repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
                commands=self._commands(),
                env=self._git_env(), events=self.events,
            )
            self._account(outcome.result)
            if not outcome.ok:
                raise RunFailed(f"planner failed: {outcome.result.error}")
        self._init_task_states()
        self._advance("building")

    def _ensure_hidden_tests(self) -> None:
        """The Tester writes hidden acceptance tests before anything is planned or
        built, at the base commit (§6.4, §23.21). Fails closed: no valid manifest
        means no run."""
        if read_model_or_none(self.store.manifest_json, HiddenTestManifest) is not None:
            return
        mode = self.config.hidden_tests_mode()
        if mode == "off":  # §23.30: the QA agent checks the finished app instead
            if self.state.tester.status == "pending":
                self.state.tester.status = "done"
                self._save()
                append_decision(self.store, "tester", "no up-front hidden tests",
                                "qa.hidden_tests is off; the QA agent checks the finished app")
            return
        if self.state.commits:  # never derive acceptance tests from builder work
            if mode == "advisory":
                return
            raise RunFailed("hidden tests are missing after tasks were merged")
        repo = self.store.repo_dir
        base = run_git(repo, ["rev-parse", "HEAD"], self._git_env()).stdout.strip()
        self.state.tester.status = "running"
        self._save()
        result = tester_station.run_tester(
            self.client, self.store, self.config, repo=repo, base=base,
            spec_text=Path(self.store.spec_md).read_text(encoding="utf-8"),
            acceptance=self._acceptance(),
            acceptance_text=Path(self.store.acceptance_json).read_text(encoding="utf-8"),
            repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
            commands=self._commands(), env=self._git_env(),
            test_env_for=lambda wt: scrubbed_env(self.sandbox_home, caches=self.caches, workdir=wt),
            events=self.events,
        )
        self._account(result.outcome.result)
        if result.manifest is None:
            self.state.tester.status = "failed"
            self._save()
            reason = result.outcome.result.error or "no valid hidden tests"
            if mode == "advisory":  # §23.30: advisory tests never stop the run
                append_decision(self.store, "tester", "no hidden tests; continuing (advisory)", reason)
                return
            raise RunFailed(f"tester failed: {reason}")
        self.state.tester.status = "done"
        self.state.tester.files = len(result.manifest.files)
        self._save()
        red = result.manifest.red_check
        append_decision(self.store, "tester", f"{len(result.manifest.files)} hidden test file(s) written",
                        "red check: " + ("not run (no test_single at base)" if not red.ran else
                                         f"{len(red.unexpected_passes)} test(s) already pass at base"))

    def _building(self) -> None:
        self._load_plan()
        self._propagate_skips()
        approved = next((t for t in self.state.tasks if t.status == "approved"), None)
        if approved is not None:
            self._merge_task_state(approved)
            return
        task = self._next_ready_task()
        if task is None:
            self._finalize()
            return
        self._build_one(task)

    # --- building helpers ---------------------------------------------------

    def _build_context(self) -> BuildContext:
        return BuildContext(
            client=self.client, store=self.store, config=self.config, repo=self.store.repo_dir,
            commands=self._commands(), baseline=self._baseline(),
            spec_text=Path(self.store.spec_md).read_text(encoding="utf-8"),
            repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
            sandbox_home=self.sandbox_home, caches=self.caches, events=self.events, budget=self.budget,
            on_checkpoint=self._backup_task_soon,
        )

    def _build_one(self, task: Task) -> None:
        ts = self._task_state(task.id)
        ts.status = "running"
        self.state.current_task = task.id
        self.state.stuck_on = self._stuck_on(task)
        self._save()

        self._refresh_new_project()

        def on_run(result: AgentResult, _ts=ts) -> None:
            _ts.builder_runs += 1
            self._account(result)
            self._save()
            self._backup_task(_ts.id)

        # build_task continues from the runs already spent (a resumed task keeps
        # its count, §10.6); on_run mirrors each new run into state.
        def on_review(result: AgentResult) -> None:
            self._account(result)
            self._save()

        result = builder_station.build_task(self._build_context(), task, on_run,
                                            prior_runs=ts.builder_runs, on_review=on_review)
        ts.builder_runs = result.builder_runs
        ts.review_rounds = result.review_rounds

        if result.status == "approved":
            ts.status = "approved"
            ts.branch = result.branch
            ts.commit = result.commit
            self._save()
            self._merge_task_state(ts)
        elif result.status == "satisfied":  # §23.32: nothing to merge, its check passes as is
            ts.status = "merged"
            ts.branch = result.branch
            ts.commit = None
            ts.reason = result.reason
            self.state.current_task = None
            append_decision(self.store, f"build/{task.id}", "task already done; nothing to merge", result.reason or "")
            self._save()
            self._bugs_after_task(task.id, None, None)
        else:
            ts.status = "failed"
            ts.branch = result.branch
            ts.commit = result.commit
            self.state.current_task = None
            kept = f"; its work is kept on branch {result.branch} in {self.store.repo_dir}" if result.branch else ""
            ts.reason = result.reason or "the gate never passed within the builder-run budget"
            append_decision(self.store, f"build/{task.id}",
                            f"task failed after {result.builder_runs} builder run(s){kept}", ts.reason)
            self._bugs_after_task(task.id, None, ts.reason)
            self._save()

    def _refresh_new_project(self) -> None:
        """A run that started from an empty project: bring commands.json and
        baseline.json up to the run branch before the next task (§23.17)."""
        commands = self._commands()
        if not commands.new_project:
            return
        limits = self.config.limits
        new_project_station.refresh_run(
            self.store.repo_dir, commands, self._baseline(),
            commands_path=Path(self.store.commands_json), baseline_path=Path(self.store.baseline_json),
            install_env=scrubbed_env(self.sandbox_home, caches=self.caches),
            test_env_for=lambda repo: scrubbed_env(self.sandbox_home, caches=self.caches, workdir=repo),
            git_env=self._git_env(), timeout=limits.command_timeout_seconds,
            max_lines=limits.tool_output_max_lines, events=self.events,
        )

    def _merge_task_state(self, ts: TaskState) -> None:
        task = self._plan_tasks[ts.id]
        branch = ts.branch or builder_station.task_branch(self.store.run_id, ts.id)
        sha = integrate_station.merge_task(
            self.store.repo_dir, task, branch, self._git_env(),
            worktree=self.store.task_worktree(ts.id), events=self.events,
        )
        ts.status = "merged"
        ts.commit = sha
        self.state.commits += 1
        self.state.current_task = None
        self._save()
        self._bugs_after_task(ts.id, sha, None)
        # Hand each merged task back as it lands, so the code is in the source
        # repo even if the run stops later (§13, §23.16).
        self.vcs.push(self.vcs.run_branch)

    def _propagate_skips(self) -> None:
        changed = True
        while changed:
            changed = False
            for ts in self.state.tasks:
                if ts.status != "pending":
                    continue
                deps = self._plan_tasks.get(ts.id)
                if deps is None:
                    continue
                dep_states = {d: self._task_state(d).status for d in deps.depends_on}
                if any(s in ("failed", "skipped") for s in dep_states.values()):
                    ts.status = "skipped"
                    ts.reason = "skipped: depends on " + ", ".join(
                        f"{d} ({s})" for d, s in dep_states.items() if s in ("failed", "skipped"))
                    changed = True
        if changed:
            self._save()

    def _next_ready_task(self) -> Task | None:
        for ts in sorted(self.state.tasks, key=lambda t: int(t.id[1:])):
            if ts.status != "pending":
                continue
            task = self._plan_tasks.get(ts.id)
            if task is None:
                continue
            if all(self._task_state(d).status == "merged" for d in task.depends_on):
                return task
        return None

    def _all_built(self) -> bool:
        return bool(self.state.tasks) and all(t.status == "merged" for t in self.state.tasks)

    def _finalize(self) -> None:
        if self.state.tasks and not any(t.status == "merged" for t in self.state.tasks):
            failed = ", ".join(f"{t.id} ({t.status})" for t in self.state.tasks if t.status == "failed")
            raise RunFailed(f"no task was built ({failed}); nothing to check yet. Continue with: "
                            f"factory run --resume {self.store.run_id} --retry-failed (spec and plan are kept)")
        result = self._final_check()
        if not result.passed:
            self._fix_or_fail(result)  # appends fix tasks (building continues) or raises RunFailed
            return
        incomplete = [f"{task.id} ({task.status})" for task in self.state.tasks
                      if task.status != "merged"]
        if incomplete:
            self._partial_or_fail(result, "final checks passed on partial output, but required tasks were not "
                                  "completed: " + ", ".join(incomplete))
            return
        self._finish_done()

    def _ticket_title(self) -> str:
        try:
            text = ticket_problem(Path(self.store.ticket_md).read_text(encoding="utf-8"))
        except OSError:
            return self.store.run_id
        return intake_station.ticket_title(text, self.store.run_id)[:200]

    def _finish_done(self) -> None:
        self.vcs.push(self.vcs.run_branch)
        pr_url = self.vcs.open_pr(self.vcs.run_branch, f"factory: {self._ticket_title()}",
                                  done_pr_body(self.state, self._acceptance()))
        self.state.pr_url = pr_url or None
        self.state.current_task = None
        self.state.stuck_on = None
        self._advance("done")
        write_summary(self.store, self.state, self._acceptance(),
                      minutes=self.budget.minutes, pr_url=pr_url,
                      code_location=self.vcs.location(self.vcs.run_branch))
        self._write_report()
        self._publish_final()

    def _final_check(self) -> FinalGateResult:
        """Check the merged run branch before ``done`` (§11.7, §23.20, §23.21) in
        a throwaway ``gate/`` worktree: ratchet build/lint/tests against the
        baseline, re-run every merged task's own check, then run the Tester's
        hidden tests (fail closed). Records counts and ``final_gate-<n>.json``."""
        from factory.gates.final_gate import Hidden, run_final_check

        repo = self.store.repo_dir
        limits = self.config.limits
        commands = self._commands()
        if commands.new_project:  # the last task's runner/deps may not be in repo/ yet (§23.17)
            commands = new_project_station.install_in_run_clone(
                repo, commands, install_env=scrubbed_env(self.sandbox_home, caches=self.caches),
                timeout=limits.command_timeout_seconds, max_lines=limits.tool_output_max_lines,
                events=self.events,
            )
        merged = [(ts.id, self._plan_tasks[ts.id].check) for ts in self.state.tasks
                  if ts.status == "merged" and ts.id in self._plan_tasks]
        mode = self.config.hidden_tests_mode()
        hidden = None if mode == "off" else Hidden(
            read_model_or_none(self.store.manifest_json, HiddenTestManifest),
            self.store.hidden_files_dir, self._acceptance())
        gate = self.store.gate_worktree
        head = run_git(repo, ["rev-parse", "HEAD"], self._git_env()).stdout.strip()
        tester_station.add_detached_worktree(repo, gate, head, self._git_env())
        gate_env = scrubbed_env(self.sandbox_home, caches=self.caches, workdir=gate)
        try:
            result, tests = run_final_check(
                gate, commands, self._baseline(), gate_env, merged, hidden=hidden,
                timeout_s=limits.command_timeout_seconds, max_lines=limits.tool_output_max_lines,
            )
            if self.config.qa.enabled and self._all_built():
                result = self._with_qa(result, gate, gate_env, commands)
            elif self.config.qa.enabled:
                append_decision(self.store, "qa", "QA not run: not every task is built",
                                "QA tests the finished app; it would only find what is still missing")
        finally:
            tester_station.remove_worktree(repo, gate, self._git_env())
        if mode == "advisory" and hidden is not None:
            result = with_advisory(result, ["hidden_tests"])
        if tests.parsed:
            self.state.tests.passing = len(tests.passing)
            self.state.tests.total = len(tests.all_ids)
        self.state.hidden.passing = sum(r.passed for r in result.hidden_tests)
        self.state.hidden.total = len(result.hidden_tests)
        self._save()
        n = 1
        while self.store.final_gate_json(n).exists():
            n += 1
        atomic_write_json(self.store.final_gate_json(n), result)
        failed = [c.name for c in result.checks if not c.passed]
        self.events.emit("gate_result", station=self.state.station,
                         detail={"final": True, "passed": result.passed, "failed": failed})
        return result

    def _with_qa(self, result: FinalGateResult, gate: Path, env: Mapping[str, str],
                 commands: "Commands") -> FinalGateResult:
        """Add the QA agent's ``qa`` row (§11.8, §23.30); skipped when the build failed."""
        if any(c.name == "build" and not c.passed for c in result.checks):
            row = GateCheck(name="qa", passed=False, output_tail="QA skipped: the build failed")
            return add_row(result, row, [])
        cycle = 1
        while qa_station.qa_report_path(self.store, cycle).exists():
            cycle += 1
        book = bugbook.load(self.store)
        run = qa_station.run_qa(
            self.client, self.store, self.config, workdir=gate, env=env, commands=commands,
            acceptance=self._acceptance(), cycle=cycle, git_env=self._git_env(), events=self.events,
            ticket_text=self._ticket(), bugs_text=bugbook.retest_text(book),
            waived=frozenset(bugbook.waived(book)),
        )
        if run.outcome is not None:
            self._account(run.outcome.result)
        verdicts = ", ".join(f"{r.id} {r.verdict}" for r in run.report.results) or run.report.note
        append_decision(self.store, "qa", f"QA pass {cycle}: {run.row.passing} of {run.row.total} criteria passed",
                        verdicts[:300])
        acceptance = self._acceptance()
        notes = bugbook.sync_from_qa(
            book, run.report, {c.id: c.statement for c in acceptance.criteria},
            [c.id for c in acceptance.criteria if c.type in qa_station.REQUIRED_TYPES], self.config.qa.max_reopens)
        bugbook.save(self.store, book)
        if notes:
            append_decision(self.store, "qa", f"bugs after QA pass {cycle}", "; ".join(notes)[:300])
        return add_row(result, run.row, run.report.results)

    def _bugs_after_task(self, task_id: str, commit: str | None, failed_reason: str | None) -> None:
        """A fix task ended: its bugs wait for retest, or go back to the developer (§11.9)."""
        if not self.config.qa.enabled:
            return
        book = bugbook.load(self.store)
        if failed_reason is None:
            touched = bugbook.mark_fixed(book, task_id, commit)
        else:
            touched = bugbook.fix_failed(book, task_id, failed_reason, self.config.qa.max_reopens)
        if touched:
            bugbook.save(self.store, book)

    def _ticket(self) -> str:
        return ticket_problem(Path(self.store.ticket_md).read_text(encoding="utf-8"))

    def _requalified(self, result: FinalGateResult) -> FinalGateResult:
        """The gate result with its ``qa`` row recomputed after "not a bug" rulings (§11.9)."""
        latest = qa_station.latest_qa_report(self.store)
        report = read_model_or_none(latest, QAReport) if latest else None
        if report is None:
            return result
        criteria = self._acceptance().criteria
        required = [c.id for c in criteria if c.type in qa_station.REQUIRED_TYPES]
        row = qa_station.qa_row(report, required, bugbook.waived(bugbook.load(self.store)),
                                {c.id: c.statement for c in criteria})
        checks = [row if c.name == "qa" else c for c in result.checks]
        return _recompute(result.model_copy(update={"checks": checks}))

    def _fix_or_fail(self, result: FinalGateResult) -> None:
        """A failed final gate: run the Fixer and append its tasks, at most
        ``final_gate_max_cycles`` times (§11.7 step 7). Fails closed: no cycles
        or budget left, or no valid fix tasks, ends the run ``failed``."""
        failed = [c.name for c in result.checks if not c.passed and c.name not in result.advisory]
        reason = "final gate failed (" + ", ".join(failed) + "): " + result.feedback_for_builder[:1000]
        cycles = self.state.final_gate_cycles
        if cycles >= self.config.limits.final_gate_max_cycles or self.budget.exhausted():
            self._partial_or_fail(result, f"{reason} [after {cycles} fix cycle(s)]")
            return
        self.state.final_gate_cycles = cycles + 1
        self.state.stuck_on = f"final gate failed; fix cycle {cycles + 1}"
        self._save()
        existing = list(self._plan_tasks.values())
        book = bugbook.load(self.store) if self.config.qa.enabled else None
        tracked = book if book is not None and bugbook.active(book) else None
        if book is not None and failed == ["qa"] and tracked is None:
            # Nothing a developer can act on: QA could not finish, or every QA failure
            # is a bug already closed as won't fix. Never spend a cycle on it (§11.9).
            stuck = [f"{b.id} {b.status}" for b in bugbook.open_bugs(book)] or ["QA did not give verdicts"]
            self._partial_or_fail(result, f"{reason} [no bug left for the developer: {', '.join(stuck)}]")
            return
        other_failures = any(name != "qa" for name in failed)
        outcome = self._run_fixer(result, cycles + 1, existing, tracked, other_failures)
        self._account(outcome.result)
        output: FixerOutput | None = outcome.output  # type: ignore[assignment]
        if output is None:
            self._partial_or_fail(result, f"{reason} [the fixer produced no valid fix tasks]")
            return
        if tracked is not None:
            output = self._triage(output, tracked, result, cycles + 1, existing)
            result = self._requalified(result)
            if not output.tasks and not output.suspect_hidden_tests:
                if result.passed:
                    append_decision(self.store, "fixer", f"fix cycle {cycles + 1}: every open bug was ruled "
                                    "not a bug; the final checks pass", "no code change needed")
                    self._finish_done()
                    return
                self._partial_or_fail(result, f"{reason} [no fix task after triage]")
                return
        rewritten = self._recheck_suspects(result, output.suspect_hidden_tests)
        if not output.tasks:
            if not rewritten:
                self._partial_or_fail(result, f"{reason} [the Tester kept every disputed hidden test and the "
                                      "fixer wrote no fix task]")
                return
            self.state.stuck_on = None
            append_decision(self.store, "fixer", f"fix cycle {cycles + 1}: no code change; final gate runs again",
                            "rewritten hidden test(s): " + ", ".join(rewritten))
            self._save()
            return
        atomic_write_json(self.store.plan_json, Plan(tasks=[*existing, *output.tasks]))
        self._plan_tasks.update({t.id: t for t in output.tasks})
        self.state.tasks += [TaskState(id=t.id, title=t.title) for t in output.tasks]
        self.state.stuck_on = None
        append_decision(self.store, "fixer", f"fix cycle {cycles + 1}: added "
                        + ", ".join(t.id for t in output.tasks), reason[:300])
        self._save()

    def _run_fixer(self, result: FinalGateResult, cycle: int, existing: list[Task], book: "BugBook | None",
                   other_failures: bool, ident: str | None = None) -> "AgentOutcome":
        return fixer_station.run_fixer(
            self.client, self.store, self.config, repo=self.store.repo_dir, cycle=cycle,
            spec_text=Path(self.store.spec_md).read_text(encoding="utf-8"),
            acceptance_text=Path(self.store.acceptance_json).read_text(encoding="utf-8"),
            existing=existing, failures=fixer_station.failures_text(result),
            failed_tasks=self._failed_tasks_text(),
            repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
            env=self._git_env(), events=self.events,
            failing_hidden=[] if "hidden_tests" in result.advisory else
            [r.name for r in result.hidden_tests if not r.passed],
            book=book, other_failures=other_failures, transcript_ident=ident,
        )

    def _triage(self, output: FixerOutput, book: "BugBook", result: FinalGateResult, cycle: int,
                existing: list[Task]) -> FixerOutput:
        """The developer's triage, QA's answers and the BA's rulings (§11.9). Bugs
        the BA rules real get one more Fixer call in this cycle to write their tasks."""
        triage = bug_triage.apply_triage(self.client, self.store, self.config, book, output.triage,
                                         ticket=self._ticket(), criteria=self._acceptance().criteria,
                                         events=self.events)
        for o in triage.outcomes:
            self._account(o.result)
        bugbook.save(self.store, book)
        if triage.must_fix:
            more = self._run_fixer(result, cycle, [*existing, *output.tasks], book, False,
                                   ident=f"cycle-{cycle}-ba")
            self._account(more.result)
            extra: FixerOutput | None = more.output  # type: ignore[assignment]
            if extra is not None:
                bug_triage.apply_triage(self.client, self.store, self.config, book, extra.triage,
                                        ticket=self._ticket(), criteria=self._acceptance().criteria,
                                        events=self.events)
                bugbook.save(self.store, book)
                output = output.model_copy(update={"tasks": [*output.tasks, *extra.tasks]})
        summary = ", ".join(f"{b.id} {b.status}" for b in book.bugs)
        append_decision(self.store, "fixer", f"fix cycle {cycle}: triage", summary[:300] or "no bugs")
        return output

    def _recheck_suspects(self, result: FinalGateResult, suspects: list[str]) -> list[str]:
        """Re-check each disputed hidden file once (§11.7 step 8, §23.28); returns the rewritten targets."""
        manifest = read_model_or_none(self.store.manifest_json, HiddenTestManifest)
        if not suspects or manifest is None:
            return []
        done = [r.target_path for r in recheck_station.load_rechecks(self.store).files]
        grouped = recheck_station.disputed_files(suspects, result.hidden_tests, manifest, done)
        if not grouped:
            append_decision(self.store, "fixer", "suspect hidden tests not re-checked",
                            "already re-checked once or not failing: " + ", ".join(suspects)[:300])
            return []
        by_target = {f.target_path: f for f in manifest.files}
        defined = tester_station.base_definitions_at(self.store.repo_dir, self._base_commit(), self._git_env())
        spec_text = Path(self.store.spec_md).read_text(encoding="utf-8")
        rewritten: list[str] = []
        for target, failing in grouped.items():
            res = recheck_station.run_recheck(
                self.client, self.store, self.config, f=by_target[target], failing=failing,
                spec_text=spec_text, acceptance=self._acceptance(), runner=self._commands().runner,
                defined=defined, events=self.events,
            )
            self._account(res.outcome.result)
            if res.decision == "rewritten":
                rewritten.append(target)
                append_decision(self.store, "tester", f"rewrote disputed hidden test {target}",
                                (res.outcome.output.reason if res.outcome.output else "")[:300])  # type: ignore[union-attr]
            elif res.decision == "keep":
                append_decision(self.store, "tester", f"kept disputed hidden test {target}",
                                (res.outcome.output.reason if res.outcome.output else "")[:300])  # type: ignore[union-attr]
            else:
                append_decision(self.store, "tester", f"could not re-check hidden test {target}; kept",
                                res.outcome.result.error or "no valid answer")
        return rewritten

    def _base_commit(self) -> str | None:
        baseline = read_model_or_none(self.store.baseline_json, Baseline)
        return baseline.head if baseline is not None else None

    # --- partial delivery (§23.28) ------------------------------------------

    def _partial_or_fail(self, result: FinalGateResult, reason: str) -> None:
        """End ``partial`` when merged work is worth handing over honestly, else fail.

        Partial needs at least one merged task, a final gate whose only failing
        check is ``hidden_tests`` (build, existing tests, ratchet, task checks,
        secrets and standards all passed: nothing that worked before is broken),
        and at least one hidden test passing when that row failed."""
        failed = {c.name for c in result.checks if not c.passed and c.name not in result.advisory}
        merged = [t for t in self.state.tasks if t.status == "merged"]
        verified = {"hidden_tests": sum(r.passed for r in result.hidden_tests),
                    "qa": sum(r.verdict == "pass" for r in result.qa)}
        if (not merged or not failed <= PARTIAL_ALLOWED_FAILURES
                or any(verified[name] == 0 for name in failed)):
            raise RunFailed(reason)
        self._finish_partial(result, reason)

    def _finish_partial(self, result: FinalGateResult, reason: str) -> None:
        rechecks = recheck_station.load_rechecks(self.store).files
        body = partial_pr_body(self.state, result, rechecks, reason, bugbook.load(self.store).bugs)
        self.vcs.push(self.vcs.run_branch)
        pr_url = self.vcs.open_pr(self.vcs.run_branch, f"factory (partial): {self._ticket_title()}", body)
        self.state.pr_url = pr_url or None
        self.state.current_task = None
        self.state.stuck_on = "partial: " + reason[:300]
        append_decision(self.store, "orchestrator", "run ended partial; merged work handed over with a PR",
                        reason[:300])
        self._advance("partial")
        write_summary(self.store, self.state, self._acceptance(), minutes=self.budget.minutes, pr_url=pr_url,
                      open_issues=[reason], code_location=self.vcs.location(self.vcs.run_branch))
        self._write_report()
        self._publish_final()

    def _failed_tasks_text(self) -> str:
        lines = []
        for ts in self.state.tasks:
            if ts.status not in ("failed", "skipped"):
                continue
            gate = read_model_or_none(self.store.task_gate_json(ts.id, ts.builder_runs), GateResult) \
                if ts.builder_runs else None
            feedback = (gate.feedback_for_builder[:500] if gate else "") or "no gate feedback"
            lines.append(f"{ts.id} {ts.title} ({ts.status}): {feedback}")
        return "\n".join(lines)

    # --- the Analyst's questions (§16, §23.45) ----------------------------

    def _clarify(self) -> None:
        """Ask the Analyst's questions together, then make the spec follow the
        answers: a non-default answer has the Analyst rewrite the spec, and spec.md
        always ends with the answers (Clarifications). Resume-safe: clarifications.json
        keeps the question ids, the answers and how far this step got."""
        data = read_model_or_none(self.store.clarifications_json, Clarifications)
        if data is None or data.applied:
            return
        self._ask_clarifications(data)
        if not data.reanalysed and any(item.changed for item in data.items):
            self._reanalyse(data)
        analyst_station.write_clarifications_section(self.store, data)
        data.applied = True
        atomic_write_json(self.store.clarifications_json, data)

    def _ask_clarifications(self, data: Clarifications) -> None:
        limits = self.config.limits
        records = []
        for item in data.items:
            if item.answer is not None:
                continue
            record = find_question(self.store, item.id) if item.id else post_question(
                self.store, "analyst", item.question, timeout_minutes=limits.question_timeout_minutes,
                now=self.now, events=self.events, max_questions=limits.max_questions)
            if record is None:  # over the question limit: the default holds
                item.answer, item.by = item.question.default, "limit"
                continue
            item.id = record.id
            records.append(record)
            atomic_write_json(self.store.clarifications_json, data)  # never post the same question twice
        atomic_write_json(self.store.clarifications_json, data)
        if not records:
            return
        ids = [r.id for r in records]
        self.state.open_questions = ids
        self.state.stuck_on = (f"waiting for your answer to {', '.join(ids)} (dashboard, or "
                               f"factory answer {self.store.run_id} {ids[0]} \"<option>\")")
        self._save()
        announce_questions(self.store.run_id, records)
        answers = wait_for_answers(self.store, records, now=self.now, sleep=self.sleep, events=self.events)
        for item in data.items:
            if item.id in answers:
                item.answer, item.by = answers[item.id].answer, answers[item.id].by  # type: ignore[assignment]
        atomic_write_json(self.store.clarifications_json, data)
        self.state.open_questions = []
        self.state.stuck_on = None
        self._save()

    def _reanalyse(self, data: Clarifications) -> None:
        """A person chose differently from the Analyst's default: rewrite spec and criteria."""
        outcome = analyst_station.run_analyst(
            self.client, self.store, self.config, repo=self.store.repo_dir,
            ticket_text=Path(self.store.ticket_md).read_text(encoding="utf-8"),
            repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
            env=self._git_env(), events=self.events, answered=data,
        )
        self._account(outcome.result)
        changed = ", ".join(i.id or "?" for i in data.items if i.changed)
        if outcome.ok:
            data.reanalysed = True
            append_decision(self.store, "analyst", f"rewrote the spec to follow the answers to {changed}",
                            "a person chose an option other than the recommended default")
        else:
            append_decision(self.store, "analyst", "kept the first spec; the answers are in its Clarifications "
                            "section, which overrides it", f"the rewrite failed: {outcome.result.error}")
        atomic_write_json(self.store.clarifications_json, data)

    # --- escalation: every model unavailable (§16 a) -----------------------

    def _escalate_models_down(self, exc: ModelUnavailable) -> str | None:
        """Ask "keep waiting" (default) / "stop now". Waiting pings the models every
        2 minutes for up to 15; when one answers, the interrupted work restarts
        (an in-progress task goes back to pending, as on resume). Returns a terminal
        outcome, or None to carry on."""
        self.events.emit("error", station=self.state.station,
                         detail={"reason": "all models unavailable", "error": str(exc)[-1000:]})
        self.state.stuck_on = "all models unavailable"
        self._save()
        if "HTTP 429" in str(exc) and not any(code in str(exc) for code in ("HTTP 5", "Timeout", "Connect")):
            # Only rate limits: waiting is the only sensible answer, so do not spend a
            # question (and its deadline) on it (§23.49).
            append_decision(self.store, "escalation", "waiting for the rate limit to clear, without asking",
                            "every model answered HTTP 429 (too many requests)")
            return self._wait_for_models()

        def on_asked(qid: str) -> None:
            self.state.open_questions = [qid]
            self._save()

        answer = ask_question(
            self.store, "escalation", escalation_question(),
            timeout_minutes=self.config.limits.question_timeout_minutes, now=self.now, sleep=self.sleep,
            on_asked=on_asked, events=self.events, max_questions=self.config.limits.max_questions,
        )
        self.state.open_questions = []
        if answer.answer.strip().lower() == STOP_NOW:
            return self._graceful_stop()
        return self._wait_for_models()

    def _wait_for_models(self) -> str | None:
        self.state.stuck_on = "waiting for a model (retry every 2 minutes, up to 15 minutes)"
        self._save()
        waited = 0
        while waited < MODEL_WAIT_SECONDS:
            if self._stop_requested():
                return self._graceful_stop()
            self.sleep(MODEL_RETRY_SECONDS)
            waited += MODEL_RETRY_SECONDS
            if self.models_back():
                append_decision(self.store, "escalation", "models are back; continuing",
                                f"a model answered after {waited // 60} minute(s) of waiting")
                self.state.stuck_on = None
                self._resume_tasks()
                return None
        self._fail(f"all models unavailable for {MODEL_WAIT_SECONDS // 60} minutes")
        return "failed"

    def _any_model_answers(self) -> bool:
        return any(self.client.ping(name).ok for name in self.config.used_models())

    # --- resume -------------------------------------------------------------

    BACKUP_EVERY_S = 60.0

    def _backup_task_soon(self, task_id: str) -> None:
        """After a checkpoint: back the task branch up, at most once a minute, so work in
        progress is on GitHub while the builder is still working (§23.49)."""
        now = time.monotonic()
        last = getattr(self, "_last_backup", {})
        if now - last.get(task_id, 0.0) < self.BACKUP_EVERY_S:
            return
        last[task_id] = now
        self._last_backup = last
        self._backup_task(task_id)

    def _backup_task(self, task_id: str) -> None:
        """Push the task branch (every checkpoint so far) to GitHub as a backup, never to
        the judged branch: the work survives this laptop (§23.49). Never fails the run."""
        backup = getattr(self.vcs, "backup", None)
        if backup is None:
            return
        try:
            backup(builder_station.task_branch(self.store.run_id, task_id))
        except Exception as exc:  # noqa: BLE001
            self.events.emit("error", station="build", detail={"reason": f"task backup failed: {exc}"})

    def retry_failed(self) -> list[str]:
        """``run --resume ID --retry-failed``: failed and skipped tasks go back to pending
        with a fresh builder budget, continuing on their saved branches, and a failed
        or partial run goes back to building with a fresh run budget. Spec, answers,
        plan and every saved file are kept: nothing is planned again (§23.49)."""
        state = self.state
        retried = [ts.id for ts in state.tasks if ts.status in ("failed", "skipped")]
        for ts in state.tasks:
            if ts.status in ("failed", "skipped"):
                ts.status, ts.reason, ts.builder_runs, ts.review_rounds = "pending", None, 0, 0
                self._archive_reviews(ts.id)
        if not retried and state.phase not in ("failed", "partial"):
            return []
        before = state.phase
        if state.tasks and before in ("failed", "partial", "final_gate", "building"):
            state.phase = "building"  # type: ignore[assignment]
            state.station = _PHASE_STATION.get("building")
        state.budget_tokens_base = state.tokens.in_ + state.tokens.out
        state.budget_started_at = self.now()
        state.final_gate_cycles = 0
        state.stuck_on = None
        state.budget_note = None
        state.current_task = None
        self.budget = self._fresh_budget()
        append_decision(self.store, "operator", f"retry of failed work requested (was {before})",
                        "keep the spec, answers and plan; retry " + (", ".join(retried) or "the final checks"))
        self.events.emit("phase_change", station="build",
                         detail={"from": before, "to": state.phase, "reason": "retry-failed"})
        self._save()
        return retried

    def _archive_reviews(self, task_id: str) -> None:
        """A retried task gets fresh review rounds: earlier reviews (counted from the
        files) move to ``before-retry-<n>/`` and stay in the trail."""
        folder = self.store.task_dir(task_id)
        reviews = sorted(folder.glob("review-*.json"))
        if not reviews:
            return
        n = 1
        while (folder / f"before-retry-{n}").exists():
            n += 1
        target = folder / f"before-retry-{n}"
        target.mkdir(parents=True)
        for path in [*reviews, *sorted(folder.glob("review-*.head"))]:
            path.rename(target / path.name)

    def _resume_tasks(self) -> None:
        for ts in self.state.tasks:
            if ts.status in ("running", "gate_failed", "changes_requested", "in_review"):
                ts.status = "pending"
                ts.branch = None
                ts.commit = None
                ts.reason = None
        self.state.current_task = None
        self._save()

    # --- state plumbing -----------------------------------------------------

    def _load_plan(self) -> None:
        if self._plan_tasks:
            return
        plan = read_model_or_none(self.store.plan_json, Plan)
        if plan is not None:
            self._plan_tasks = {t.id: t for t in plan.tasks}

    def _init_task_states(self) -> None:
        self._load_plan()
        if not self.state.tasks:
            self.state.tasks = [
                TaskState(id=t.id, title=t.title) for t in self._plan_tasks.values()
            ]
            self._save()

    def _task_state(self, task_id: str) -> TaskState:
        for ts in self.state.tasks:
            if ts.id == task_id:
                return ts
        raise KeyError(task_id)

    def _stuck_on(self, task: Task) -> str | None:
        ts = self._task_state(task.id)
        if ts.builder_runs >= self.config.limits.task_max_builder_runs - 1:
            return f"{task.id} is on its last builder run"
        return None

    def _account(self, result: AgentResult) -> None:
        self.state.tokens.in_ += result.tokens_in
        self.state.tokens.out += result.tokens_out
        self.state.cost_usd += result.cost_usd
        self.budget.add_tokens(result.tokens_in, result.tokens_out)
        warning = self.budget.warning()
        if warning != self.state.budget_note:  # shown beside the run, never as "stuck on" (§23.38)
            self.state.budget_note = warning
            if warning:
                self.events.emit("budget_warning", detail={"reason": warning})

    def _advance(self, phase: str) -> None:
        self.events.emit("phase_change", station=_PHASE_STATION.get(phase),
                         detail={"from": self.state.phase, "to": phase})
        self.state.phase = phase  # type: ignore[assignment]
        self.state.station = _PHASE_STATION.get(phase)
        self._save()

    def _fail(self, reason: str, trace: str | None = None) -> None:
        self.state.phase = "failed"
        self.state.stuck_on = reason
        self._save()
        detail: dict[str, object] = {"reason": reason}
        if trace:
            detail["traceback"] = trace[-4000:]
        self.events.emit("error", station=self.state.station, detail=detail)
        append_decision(self.store, "orchestrator", "run failed", reason)
        location = self.vcs.location(self.vcs.run_branch) if self.state.commits else None
        write_summary(self.store, self.state, self._acceptance_or_empty(),
                      minutes=self.budget.minutes, open_issues=[reason], code_location=location)
        self._write_report()
        self._publish_final()  # merged tasks and the trail still reach GitHub

    def _graceful_stop(self) -> str:
        """Finish gracefully on a STOP (§15). The working phase is left as-is so
        ``--resume`` continues from here; only the outcome is reported as stopped."""
        self._save()
        self.events.emit("phase_change", station=self.state.station,
                         detail={"phase": self.state.phase, "reason": "STOP requested"})
        self._write_report()
        return "stopped"

    def _write_report(self) -> None:
        """report.json (§6.14) at every end of a run. A report problem never fails the run."""
        try:
            write_report(self.store)
        except Exception as exc:  # noqa: BLE001
            self.events.emit("error", station=self.state.station,
                             detail={"reason": f"report.json not written: {exc}"})

    def _stop_requested(self) -> bool:
        return Path(self.store.stop_file).exists()

    def _save(self) -> None:
        self.state = self.store.save_state(self.state)

    # --- cached file reads --------------------------------------------------

    def _commands(self) -> Commands:
        commands = read_model_or_none(self.store.commands_json, Commands)
        if commands is None:
            raise RunFailed("commands.json is missing or invalid")
        return commands

    def _baseline(self) -> Baseline:
        baseline = read_model_or_none(self.store.baseline_json, Baseline)
        if baseline is None:
            raise RunFailed("baseline.json is missing or invalid")
        return baseline

    def _acceptance(self) -> Acceptance:
        acceptance = read_model_or_none(self.store.acceptance_json, Acceptance)
        if acceptance is None:
            raise RunFailed("acceptance.json is missing or invalid")
        return acceptance

    def _acceptance_or_empty(self) -> Acceptance:
        from factory.models import AcceptanceCriterion

        acceptance = read_model_or_none(self.store.acceptance_json, Acceptance)
        if acceptance is not None:
            return acceptance
        return Acceptance(criteria=[AcceptanceCriterion(
            id="AC-0", statement="Existing behaviour and existing tests keep working",
            type="non_functional", source_quote=None, how_to_verify="ratchet",
        )])

    # --- resume skip predicates --------------------------------------------

    def _mapper_done(self) -> bool:
        from factory.models import check_repo_map_headings

        if read_model_or_none(self.store.commands_json, Commands) is None:
            return False
        path = Path(self.store.repo_map_md)
        return path.exists() and not check_repo_map_headings(path.read_text(encoding="utf-8"))

    def _analyst_done(self) -> bool:
        from factory.models import check_spec_headings

        if read_model_or_none(self.store.acceptance_json, Acceptance) is None:
            return False
        path = Path(self.store.spec_md)
        return path.exists() and not check_spec_headings(path.read_text(encoding="utf-8"))
