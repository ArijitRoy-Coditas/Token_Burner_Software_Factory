"""Planner station (SPEC §5.1 station 5, FR-5).

Runs the Planner agent (read-only on ``repo/``) and writes ``plan.json`` after the
code-owned plan validation (§6.5, AC-5.2: unique ids, resolvable deps, no cycles,
AC coverage, the contract-dependency rule, 1–12 tasks) with up to two repairs.

After a change request (§5.3) it re-plans only the remaining work: ``done_tasks``
(already merged) are listed in its input and kept at the top of ``plan.json``; new
tasks are numbered from ``first_id`` and depend only on each other.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.models import Acceptance, Plan, Task, validate_plan
from factory.runstore import RunStore, atomic_write_json
from factory.stations.agents import AgentOutcome, run_role
from factory.tools.context import EventSink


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
    env: Mapping[str, str],
    events: EventSink | None = None,
    done_tasks: Sequence[Task] = (),
    first_id: int = 1,
) -> AgentOutcome:
    """Run the Planner, validate the plan, write plan.json."""

    def validate(plan: Plan) -> list[str]:  # type: ignore[override]
        return validate_plan(plan, acceptance, first_id=first_id, require_coverage=not done_tasks)

    if first_id > 1:
        spec_text += replan_note(done_tasks, first_id)

    outcome = run_role(
        client=client, store=store, config=config, role="planner",
        model=config.model_for_role("planner"), output_model=Plan,
        template_vars={"spec": spec_text, "acceptance": acceptance_text, "repo_map": repo_map_text},
        workdir=repo, write_base=None, env=env, transcript_ident="planner",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=validate,  # type: ignore[arg-type]
    )
    if outcome.output is None:
        return outcome
    atomic_write_json(Path(store.plan_json), Plan(tasks=[*done_tasks, *outcome.output.tasks]))
    return outcome


def replan_note(done_tasks: Sequence[Task], first_id: int) -> str:
    """Appended to the spec the Planner reads when re-planning after a change request."""
    done = "\n".join(f"- {t.id}: {t.title}" for t in done_tasks) or "- none"
    return (
        "\n\n## Re-plan after a change request (from the factory)\n"
        "These tasks are already merged; their code is in the repo. Do not redo them:\n"
        f"{done}\n"
        "Plan only the remaining work, including any change the change request makes to merged work. "
        f"Number new tasks from T{first_id}. New tasks depend only on other new tasks.\n"
    )
