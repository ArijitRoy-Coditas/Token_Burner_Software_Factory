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

Change requests (§5.3, FR-22): before each step the next unabsorbed
``change_requests/CR-<n>.md`` is folded in — appended to ``ticket.md``, the old
spec/plan archived, unmerged tasks dropped — and the run goes back to
``analysing``; the Planner then plans only the remaining work.
"""

import json
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from factory import changes
from factory.budgets import Budget
from factory.config import FactoryConfig
from factory.engines.base import AgentResult
from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.llm.client import LLMClient, ModelUnavailable
from factory.models import (
    Acceptance,
    Baseline,
    Commands,
    Plan,
    RunState,
    Task,
    TaskState,
)
from factory.questions import STOP_NOW, escalation_question
from factory.questions import ask as ask_question
from factory.reporting.report import write_report
from factory.reporting.summary import append_decision, write_summary
from factory.runstore import RunStore, atomic_write_text, lock_run, read_model_or_none
from factory.sandbox.env import scrubbed_env
from factory.stations import analyst as analyst_station
from factory.stations import baseline as baseline_station
from factory.stations import builder as builder_station
from factory.stations import intake as intake_station
from factory.stations import integrate as integrate_station
from factory.stations import mapper as mapper_station
from factory.stations import new_project as new_project_station
from factory.stations import planner as planner_station
from factory.stations import preflight as preflight_station
from factory.stations.builder import BuildContext
from factory.vcs.local import LocalVCS

INPUTS_FILE = "inputs.json"
MODEL_RETRY_SECONDS = 120  # §16 (a) "keep waiting": retry every 2 minutes …
MODEL_WAIT_SECONDS = 15 * 60  # … for up to 15 minutes
CHANGE_PHASES = ("analysing", "planning", "building", "done")  # where a change request is absorbed

_PHASE_STATION = {
    "preflight": "preflight", "intake": "intake", "mapping": "mapper",
    "analysing": "analyst", "planning": "planner", "building": "build",
}


class RunFailed(Exception):
    """The run cannot continue (e.g. preflight failed, an agent station failed)."""


@dataclass
class _Inputs:
    repo_source: str
    ticket_path: str


class Orchestrator:
    """Drives one run from preflight to summary (SPEC §5.3)."""

    def __init__(self, config: FactoryConfig, store: RunStore, client: LLMClient):
        self.config = config
        self.store = store
        self.client = client
        self.events = EventWriter(store.events_jsonl, store.run_id)
        self.skip_doctor = False
        self.state = store.load_state()
        self.budget = Budget(config.limits.run_max_tokens, config.limits.run_max_minutes)
        # Tokens spent before a resume still count against run_max_tokens (§10.6).
        self.budget.add_tokens(self.state.tokens.in_, self.state.tokens.out)
        self.sandbox_home = store.sandbox_home
        self.caches = config.home_path() / "caches"
        self.inputs = self._load_inputs()
        self.vcs = LocalVCS(store.run_id, store.repo_dir, self._git_env(), events=self.events,
                            source=self.inputs.repo_source)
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
        (store.run_dir / INPUTS_FILE).write_text(
            json.dumps({"repo_source": str(Path(repo_source).resolve()), "ticket_path": str(Path(ticket_path).resolve())}),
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

    def _load_inputs(self) -> _Inputs:
        path = self.store.run_dir / INPUTS_FILE
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return _Inputs(data["repo_source"], data["ticket_path"])
        # fall back to the clone's origin (git clone --local sets it to the source)
        origin = run_git(self.store.repo_dir, ["remote", "get-url", "origin"], self._git_env())
        return _Inputs(origin.stdout.strip(), str(self.store.ticket_md))

    def _git_env(self) -> Mapping[str, str]:
        return scrubbed_env(self.sandbox_home, caches=self.caches)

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
            if self._absorb_change():
                continue
            phase = self.state.phase
            if phase in ("done", "failed", "stopped"):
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
        delta = datetime.now(timezone.utc) - self.state.started_at
        return max(0.0, delta.total_seconds())

    # --- phase handlers -----------------------------------------------------

    def _preflight(self) -> None:
        if not self.skip_doctor:
            checks = preflight_station.run_doctor(self.config, self.client, repo=None)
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
                test_env=lambda: scrubbed_env(self.sandbox_home, caches=self.caches, workdir=repo),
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
            self._maybe_ask_blocking_question(outcome.output)
        self._advance("planning")

    def _planning(self) -> None:
        if read_model_or_none(self.store.plan_json, Plan) is None:
            done_tasks, first_id = self._replan_inputs()
            acceptance = self._acceptance()
            outcome = planner_station.run_planner(
                self.client, self.store, self.config, repo=self.store.repo_dir,
                spec_text=Path(self.store.spec_md).read_text(encoding="utf-8"),
                acceptance=acceptance,
                acceptance_text=Path(self.store.acceptance_json).read_text(encoding="utf-8"),
                repo_map_text=Path(self.store.repo_map_md).read_text(encoding="utf-8"),
                env=self._git_env(), events=self.events, done_tasks=done_tasks, first_id=first_id,
            )
            self._account(outcome.result)
            if not outcome.ok:
                raise RunFailed(f"planner failed: {outcome.result.error}")
        self._init_task_states()
        self._advance("building")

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

        # build_task continues from the runs already spent (a resumed task keeps
        # its count, §10.6); on_run mirrors each new run into state.
        result = builder_station.build_task(self._build_context(), task, on_run,
                                            prior_runs=ts.builder_runs)
        ts.builder_runs = result.builder_runs

        if result.status == "approved":
            ts.status = "approved"
            ts.branch = result.branch
            ts.commit = result.commit
            self._save()
            self._merge_task_state(ts)
        else:
            ts.status = "failed"
            ts.branch = result.branch
            ts.commit = result.commit
            self.state.current_task = None
            kept = f"; its work is kept on branch {result.branch} in {self.store.repo_dir}" if result.branch else ""
            append_decision(self.store, f"build/{task.id}",
                            f"task failed after {result.builder_runs} builder run(s){kept}",
                            "the gate never passed within the builder-run budget")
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

    def _finalize(self) -> None:
        self._update_final_tests()
        self.vcs.push(self.vcs.run_branch)
        pr_url = self.vcs.open_pr(self.vcs.run_branch, f"factory: {self.store.run_id}", "")
        self.state.current_task = None
        self.state.stuck_on = None
        self._advance("done")
        write_summary(self.store, self.state, self._acceptance(),
                      minutes=self.budget.minutes, pr_url=pr_url,
                      code_location=self.vcs.location(self.vcs.run_branch))
        self._write_report()

    def _update_final_tests(self) -> None:
        from factory.gates.runner import RunEnv, run_tests

        commands = self._commands()
        renv = RunEnv(self.store.repo_dir, scrubbed_env(self.sandbox_home, caches=self.caches, workdir=self.store.repo_dir),
                      self.config.limits.command_timeout_seconds, self.config.limits.tool_output_max_lines)
        tests = run_tests(commands, renv)
        if tests.parsed:
            self.state.tests.passing = len(tests.passing)
            self.state.tests.total = len(tests.all_ids)
        self._save()

    # --- change requests (§5.3, FR-22) -------------------------------------

    def _absorb_change(self) -> bool:
        """Fold the next change request into the run. Every step is idempotent and
        the state save is the commit point, so a kill half-way just redoes it."""
        if self.state.phase not in CHANGE_PHASES or any(t.status == "approved" for t in self.state.tasks):
            return False  # an approved task merges first; it is finished work
        pending = changes.next_change(self.store, self.state.change_requests)
        if pending is None:
            return False
        n, text = pending
        ticket = Path(self.store.ticket_md)
        body = ticket.read_text(encoding="utf-8")
        section = changes.ticket_section(n, text)
        if section not in body:
            atomic_write_text(ticket, body.rstrip("\n") + "\n" + section)
        archive = changes.archive_dir(self.store, n)
        archive.mkdir(parents=True, exist_ok=True)
        transcripts = Path(self.store.transcripts_dir)
        for path in [Path(self.store.spec_md), Path(self.store.acceptance_json), Path(self.store.plan_json),
                     *transcripts.glob("analyst-*"), *transcripts.glob("planner-*")]:
            if path.exists():
                path.replace(archive / path.name)
        dropped = [t.id for t in self.state.tasks if t.status != "merged"]
        self.state.tasks = [t for t in self.state.tasks if t.status == "merged"]
        self.state.change_requests = n
        self.state.current_task = None
        self.state.stuck_on = None
        self._plan_tasks = {}
        self.events.emit("change_request", station=self.state.station, detail={
            "n": n, "text": text[:1000], "from_phase": self.state.phase, "dropped_tasks": dropped})
        append_decision(self.store, "orchestrator", f"absorbed change request {n}",
                        f"re-analysing and re-planning; kept {len(self.state.tasks)} merged task(s), "
                        f"dropped unmerged {', '.join(dropped) or 'none'}")
        self._advance("analysing")
        return True

    def _replan_inputs(self) -> tuple[list[Task], int]:
        """Merged tasks to keep and the first free task number, from the newest plan
        archived by a change request (``[], 1`` on a first plan)."""
        merged = {t.id for t in self.state.tasks if t.status == "merged"}
        for n in range(self.state.change_requests, 0, -1):
            old = read_model_or_none(changes.archive_dir(self.store, n) / "plan.json", Plan)
            if old is not None:
                return [t for t in old.tasks if t.id in merged], max(int(t.id[1:]) for t in old.tasks) + 1
        return [], 1

    # --- blocking question (§16) -------------------------------------------

    def _maybe_ask_blocking_question(self, output) -> None:
        question = getattr(output, "blocking_question", None)
        if question is None:
            return
        qid = None

        def on_asked(new_id: str) -> None:
            nonlocal qid
            qid = new_id
            self.state.open_questions = [new_id]
            self.state.stuck_on = "a blocking question from the analyst"
            self._save()

        ask_question(self.store, "analyst", question,
                     timeout_minutes=self.config.limits.question_timeout_minutes, on_asked=on_asked,
                     now=self.now, sleep=self.sleep, events=self.events,
                     max_questions=self.config.limits.max_questions)
        self.state.open_questions = []
        self.state.stuck_on = None
        self._save()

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

    def _resume_tasks(self) -> None:
        for ts in self.state.tasks:
            if ts.status in ("running", "gate_failed", "changes_requested", "in_review"):
                ts.status = "pending"
                ts.branch = None
                ts.commit = None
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
        known = {t.id for t in self.state.tasks}
        new = [TaskState(id=t.id, title=t.title) for t in self._plan_tasks.values() if t.id not in known]
        if new:  # a re-plan after a change request adds to the merged tasks
            self.state.tasks += new
            self._save()

    def _task_state(self, task_id: str) -> TaskState:
        for ts in self.state.tasks:
            if ts.id == task_id:
                return ts
        raise KeyError(task_id)

    def _stuck_on(self, task: Task) -> str | None:
        warning = self.budget.warning()
        if warning:
            return warning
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
        if warning and self.state.stuck_on is None:
            self.state.stuck_on = warning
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
