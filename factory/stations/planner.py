"""Planner station (SPEC §5.1 station 5, FR-5).

Runs the Planner agent (read-only on ``repo/``) and writes ``plan.json`` after the
code-owned plan validation (§6.5, AC-5.2: unique ids, resolvable deps, no cycles,
AC coverage, the contract-dependency rule, 1–12 tasks) with up to two repairs.
"""

from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.gates.integrity import is_test_file
from factory.llm.client import LLMClient
from factory.models import Acceptance, Commands, Plan, validate_plan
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

    def validate(plan: Plan) -> list[str]:  # type: ignore[override]
        return validate_plan(plan, acceptance) + check_known_commands(plan, commands)

    available_checks = ", ".join(k for k in ("test", "test_single", "build", "lint") if getattr(commands, k))
    if commands.new_project:
        available_checks = (available_checks or "not yet detected") + "; the first task may create the manifest and a runnable check"
    outcome = run_role(
        client=client, store=store, config=config, role="planner",
        model=config.model_for_role("planner"), output_model=Plan,
        template_vars={"spec": spec_text, "acceptance": acceptance_text, "repo_map": repo_map_text,
                       "available_checks": available_checks or "none detected"},
        workdir=repo, write_base=None, env=env, transcript_ident="planner",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=validate,  # type: ignore[arg-type]
    )
    if outcome.output is None:
        return outcome
    atomic_write_json(Path(store.plan_json), outcome.output)
    return outcome
