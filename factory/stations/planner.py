"""Planner station (SPEC §5.1 station 5, FR-5).

Runs the Planner agent (read-only on ``repo/``) and writes ``plan.json`` after the
code-owned plan validation (§6.5, AC-5.2: unique ids, resolvable deps, no cycles,
AC coverage, the contract-dependency rule, 1–12 tasks) with up to two repairs.
"""

from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.models import Acceptance, Plan, validate_plan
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
) -> AgentOutcome:
    """Run the Planner, validate the plan, write plan.json."""

    def validate(plan: Plan) -> list[str]:  # type: ignore[override]
        return validate_plan(plan, acceptance)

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
    atomic_write_json(Path(store.plan_json), outcome.output)
    return outcome
