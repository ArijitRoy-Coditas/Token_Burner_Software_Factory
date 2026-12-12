"""Planner station (SPEC §5.1 station 5, FR-5).

Runs the Planner agent (read-only on ``repo/``) and writes ``plan.json`` after the
code-owned plan validation (§6.5, AC-5.2: unique ids, resolvable deps, no cycles,
AC coverage, the contract-dependency rule, 1–12 tasks) with up to two repairs.
"""

from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.gates.integrity import is_test_file, run_git
from factory.llm.client import LLMClient
from factory.models import Acceptance, Commands, Plan, validate_plan
from factory.reporting.summary import append_decision
from factory.runstore import RunStore, atomic_write_json
from factory.stations.agents import AgentOutcome, run_role
from factory.tools.context import EventSink


def check_known_commands(plan: Plan, commands: Commands) -> list[str]:
    """Reject impossible task checks before a Builder spends any steps."""
    errors = [f"{task.id}: a test task must add or change a concrete test file. "
              "Omit check-only tasks; attach their criteria to the task performing the implementation."
              for task in plan.tasks if task.kind == "test" and not any(path.strip() for path in task.files_hint)]
    if commands.new_project:
        # The initial manifest can create a test or build command.
        return errors
    for task in plan.tasks:
        command, _, target = task.check.partition(":")
        if not getattr(commands, command):
            errors.append(f"{task.id}: '{task.check}' is unavailable in this repository; choose a real runnable check or merge verification into its implementing task")
        elif command == "test_single" and commands.runner in ("pytest", "jest", "vitest"):
            test_path = target.split("::", 1)[0]
            if not is_test_file(test_path, commands.runner):
                errors.append(f"{task.id}: '{test_path}' is not a recognized {commands.runner} test file. "
                              "Choose the full 'test' check or name the actual test file, not the implementation.")
    return errors


def check_test_targets(plan: Plan, existing: set[str]) -> list[str]:
    """A task's ``test_single`` target must exist before the task runs: in the repo
    at base, or written by the task itself or one of its dependencies (§23.32).

    Live run 20261211-234650: T1-T3 checked tests/test_app.py, which only the
    last task T4 created, so T1 had to write the tests and build the whole app to
    pass its own check, and T2/T3 had nothing left to do."""
    tasks = {t.id: t for t in plan.tasks}

    def ancestors(task_id: str) -> set[str]:
        seen: set[str] = set()
        fringe = list(tasks[task_id].depends_on) if task_id in tasks else []
        while fringe:
            dep = fringe.pop()
            if dep in seen or dep not in tasks:
                continue
            seen.add(dep)
            fringe.extend(tasks[dep].depends_on)
        return seen

    errors: list[str] = []
    for task in plan.tasks:
        command, _, target = task.check.partition(":")
        path = target.split("::", 1)[0].strip()
        if command != "test_single" or not path or path in existing:
            continue
        writers = {task.id, *ancestors(task.id)}
        if any(path in tasks[w].files_hint for w in writers if w in tasks):
            continue
        later = [t.id for t in plan.tasks if path in t.files_hint and t.id not in writers]
        where = f"only {', '.join(later)} creates it, after {task.id}" if later else "no task creates it"
        errors.append(f"{task.id}: its check runs {path}, but {where}. Each task must be checkable on its own: "
                      f"put the test file {task.id} needs in {task.id}'s files_hint (it writes its own tests), "
                      "or check a test file that already exists")
    return errors


def normalize_plan_checks(plan: Plan, commands: Commands) -> list[str]:
    """Prefer the stronger full test when repairing a narrow class of plan mistakes.

    Never hide missing test tools or change feature intent. A terminal run-only
    task can be folded into its dependency only when that one dependency already
    waits for all the others; all criterion IDs are carried to the full check.
    """
    if not commands.test or commands.new_project or commands.runner not in ("pytest", "jest", "vitest"):
        return []
    tasks = {t.id: t for t in plan.tasks}
    if len(tasks) != len(plan.tasks):
        return []
    notes = []

    def ancestors(task_id: str) -> set[str]:
        visited = {task_id}
        fringe = [task_id]
        while fringe:
            current = tasks.get(fringe.pop())
            if current:
                for dep in current.depends_on:
                    if dep not in visited:
                        visited.add(dep)
                        fringe.append(dep)
        return visited

    for task in plan.tasks:
        check, _, arg = task.check.partition(":")
        if check == "test_single" and not is_test_file(arg.split("::", 1)[0], commands.runner):
            tasks[task.id] = task.model_copy(update={"check": "test"})
            notes.append(f"{task.id}: upgraded invalid named test target to the full test suite")
    referenced = {dep for task in tasks.values() for dep in task.depends_on}
    for task in plan.tasks:
        if (task.kind != "test" or task.id in referenced or any(h.strip() for h in task.files_hint)
            or task.check != "test" or not task.depends_on
            or not task.title.lower().startswith(("verify ", "run ", "check ", "confirm "))
            or not set(task.depends_on).issubset(tasks)):
            continue
        expected = set(task.depends_on)
        parent_id = next((d for d in reversed(task.depends_on) if expected <= ancestors(d)), None)
        parent = tasks.get(parent_id) if parent_id else None
        if parent is None or not parent.files_hint or parent.kind in ("fix", "merge_fix"):
            continue
        tasks[parent.id] = parent.model_copy(update={"check": "test", "parallel_safe": False,
            "covers": list(dict.fromkeys([*parent.covers, *task.covers])),
            "description": parent.description + " Run the full suite, including unchanged baseline tests."})
        del tasks[task.id]
        notes.append(f"{task.id}: folded its terminal verification and criteria into {parent.id}'s full test suite")
    # Builder's normal task already includes its unit tests. For a single
    # standalone feature plus its own small test task, make that one gateable
    # change rather than sending a second Builder to rewrite the same tests.
    if len(tasks) == 2:
        feature, test = tasks.values()
        if (feature.kind in ("feature", "fix") and test.kind == "test"
            and not feature.depends_on and test.depends_on == [feature.id]
            and 1 <= len(feature.files_hint) <= 2 and 1 <= len(test.files_hint) <= 2
            and all(is_test_file(path, commands.runner) for path in test.files_hint)
            and not any(is_test_file(path, commands.runner) for path in feature.files_hint)
            and (feature.check == "test" or (feature.check.startswith("test_single:")
                 and feature.check.split(":", 1)[1].split("::", 1)[0] in test.files_hint))
            and (test.check == "test" or test.check.startswith("test_single:"))):
            tasks[feature.id] = feature.model_copy(update={
                "description": feature.description + " Then add its tests: " + test.description,
                "files_hint": list(dict.fromkeys([*feature.files_hint, *test.files_hint])),
                "covers": list(dict.fromkeys([*feature.covers, *test.covers])),
                "check": "test", "parallel_safe": False,
            })
            del tasks[test.id]
            notes.append(f"{test.id}: combined the single feature and its own tests in {feature.id} with the full suite")
    plan.tasks = list(tasks.values())
    return notes


def run_planner(
    client: LLMClient,
    store: RunStore,
    config: FactoryConfig,
    *,
    repo: Path,
    spec_text: str,
    acceptance: Acceptance,
    acceptance_text: str,
    repo_map_text: str,
    commands: Commands,
    env: Mapping[str, str],
    events: EventSink | None = None,
) -> AgentOutcome:
    """Run the Planner, validate the plan, write plan.json."""

    notes: list[str] = []
    listed = run_git(repo, ["ls-files"], env)
    existing = set(listed.stdout.splitlines()) if listed.returncode == 0 else set()

    def validate(plan: Plan) -> list[str]:  # type: ignore[override]
        notes[:] = normalize_plan_checks(plan, commands) if config.roles.planner and config.roles.planner.normalize_test_checks else []
        return (validate_plan(plan, acceptance) + check_known_commands(plan, commands)
                + check_test_targets(plan, existing))

    available_checks = ", ".join(k for k in ("test", "test_single", "build", "lint") if getattr(commands, k))
    if commands.new_project:
        available_checks = (available_checks or "not yet detected") + "; the first task may create the manifest and a runnable check"
    outcome = run_role(
        client=client, store=store, config=config, role="planner",
        model=config.model_for_role("planner"), output_model=Plan,
        template_vars={"spec": spec_text, "acceptance": acceptance_text, "repo_map": repo_map_text,
                       "available_checks": available_checks or "none detected",
                       "new_project": bool(commands.new_project)},
        workdir=repo, write_base=None, env=env, transcript_ident="planner",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=validate,  # type: ignore[arg-type]
    )
    if outcome.output is None:
        return outcome
    atomic_write_json(Path(store.plan_json), outcome.output)
    for note in notes:
        append_decision(store, "planner", note, "full tests and original acceptance criteria retained")
    return outcome
