"""Fixer station (SPEC §11.7 step 7): turn a failed final gate into fix tasks.

The Fixer reads the run clone (read-only) and the failure list: gate rows,
hidden test **names and JUnit messages only** (never hidden test source), and
failed/skipped tasks with their last feedback. Code validates its tasks
(``validate_fix_tasks``, plus at least one task) with the station repair loop.
How many cycles may run is the orchestrator's budget (``final_gate_max_cycles``).
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.llm.client import LLMClient
from factory.models import FinalGateResult, FixerOutput, Task, validate_fix_tasks
from factory.runstore import RunStore
from factory.stations.agents import AgentOutcome, run_role

FAILURES_MAX_CHARS = 6000


def failures_text(result: FinalGateResult) -> str:
    """The failure list for the Fixer, bounded. Hidden rows already hold only
    test names and JUnit messages (``gates/hidden.run_hidden``)."""
    parts = [f"[{c.name}]\n{(c.output_tail or 'failed').strip()}" for c in result.checks if not c.passed]
    if result.feedback_for_builder and not parts:
        parts.append(result.feedback_for_builder)
    return "\n\n".join(parts)[:FAILURES_MAX_CHARS]


def validate_fixer_output(output: FixerOutput, existing: Sequence[Task]) -> list[str]:
    if not output.tasks:
        return ["the final gate failed: write at least one fix task (kind 'fix')"]
    return validate_fix_tasks(output.tasks, existing)


def run_fixer(client: LLMClient, store: RunStore, config: FactoryConfig, *, repo: Path, cycle: int,
              spec_text: str, acceptance_text: str, existing: Sequence[Task], failures: str,
              failed_tasks: str, repo_map_text: str, env: Mapping[str, str],
              events: EventWriter | None = None) -> AgentOutcome:
    plan_so_far = "\n".join(f"{t.id} [{t.kind}] {t.title} (check: {t.check})" for t in existing)
    return run_role(
        client=client, store=store, config=config, role="fixer",
        model=config.model_for_role("fixer"), output_model=FixerOutput,
        template_vars={
            "spec": spec_text, "acceptance": acceptance_text, "plan_so_far": plan_so_far,
            "failures": failures, "failed_and_skipped_tasks": failed_tasks or "none",
            "repo_map": repo_map_text,
        },
        workdir=repo, write_base=None, env=env, transcript_ident=f"cycle-{cycle}",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=lambda out: validate_fixer_output(out, existing),  # type: ignore[arg-type]
    )
