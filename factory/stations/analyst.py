"""Analyst station (SPEC §5.1 station 3, FR-3).

Runs the Analyst agent (read-only on ``repo/``) and writes ``spec.md``,
``acceptance.json`` and ``decisions.md``. Two code-owned steps wrap the agent:
the source-quote substring check (§6.3, with up to two repairs) and appending
``AC-0`` (existing behaviour keeps working), which only code may add. A
``blocking_question`` is handled by the orchestrator via the questions stub (§16);
the Analyst's spec already reflects its recommended default, so the run proceeds.
"""

from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.models import (
    Acceptance,
    AcceptanceCriterion,
    AnalystOutput,
    check_source_quotes,
)
from factory.runstore import RunStore, atomic_write_json, atomic_write_text
from factory.stations.agents import AgentOutcome, run_role
from factory.stations.intake import ticket_problem
from factory.reporting.summary import append_assumptions
from factory.tools.context import EventSink

AC0 = AcceptanceCriterion(
    id="AC-0",
    statement="Existing behaviour and existing tests keep working",
    type="non_functional",
    source_quote=None,
    how_to_verify="the ratchet enforces that every baseline-passing test still passes",
)


def run_analyst(
    client: LLMClient,
    store: RunStore,
    config: FactoryConfig,
    *,
    repo: Path,
    ticket_text: str,
    repo_map_text: str,
    env: Mapping[str, str],
    events: EventSink | None = None,
) -> AgentOutcome:
    """Run the Analyst, validate source quotes, write spec/acceptance/decisions."""

    problem = ticket_problem(ticket_text)

    def validate(output: AnalystOutput) -> list[str]:  # type: ignore[override]
        return check_source_quotes(output.acceptance, problem)

    outcome = run_role(
        client=client, store=store, config=config, role="analyst",
        model=config.model_for_role("analyst"), output_model=AnalystOutput,
        template_vars={"ticket": problem, "repo_map": repo_map_text},
        workdir=repo, write_base=None, env=env, transcript_ident="analyst",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=validate,  # type: ignore[arg-type]
        finish_only_repair=True,
    )
    if outcome.output is None:
        return outcome
    out: AnalystOutput = outcome.output  # type: ignore[assignment]

    atomic_write_text(Path(store.spec_md), out.spec_md.rstrip() + "\n")
    acceptance = Acceptance(criteria=[*out.acceptance, AC0])
    atomic_write_json(Path(store.acceptance_json), acceptance)
    append_assumptions(store, "analyst", out.assumptions)
    return outcome
