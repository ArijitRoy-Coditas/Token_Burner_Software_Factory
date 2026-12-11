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
from factory import bugs as bugbook
from factory.models import BugBook, FinalGateResult, FixerOutput, Task, validate_fix_tasks
from factory.runstore import RunStore
from factory.stations.agents import AgentOutcome, run_role
from factory.stations.bug_triage import validate_triage

FAILURES_MAX_CHARS = 6000


def failures_text(result: FinalGateResult) -> str:
    """The failure list for the Fixer, bounded. Hidden rows already hold only
    test names and JUnit messages (``gates/hidden.run_hidden``)."""
    parts = [f"[{c.name}]\n{(c.output_tail or 'failed').strip()}" for c in result.checks
             if not c.passed and c.name not in result.advisory]
    if result.feedback_for_builder and not parts:
        parts.append(result.feedback_for_builder)
    return "\n\n".join(parts)[:FAILURES_MAX_CHARS]


def validate_fixer_output(output: FixerOutput, existing: Sequence[Task],
                          failing_hidden: Sequence[str] = (), book: BugBook | None = None,
                          other_failures: bool = True) -> list[str]:
    """``other_failures``: a final-gate row other than ``qa`` failed, so ruling QA
    bugs "not a bug" alone cannot make the gate pass."""
    """At least one fix task or one suspect hidden test (§23.28); suspects must
    name failing hidden tests."""
    errors: list[str] = []
    unknown = [s for s in output.suspect_hidden_tests
               if not any(s.strip() and (s.strip() == n or s.strip() in n or n in s.strip()) for n in failing_hidden)]
    if unknown:
        listed = ", ".join(failing_hidden[:10]) or "none"
        errors.append(f"suspect_hidden_tests must name failing hidden tests ({listed}); unknown: "
                      + ", ".join(unknown))
    if book is not None and bugbook.active(book):
        errors += validate_triage(output.triage, book, {t.id for t in output.tasks})
    elif output.triage:
        errors.append("there are no bugs to triage; leave triage empty")
    disputes_qa = any(d.decision != "accept" for d in output.triage) and not other_failures
    if not output.tasks and not output.suspect_hidden_tests and not disputes_qa:
        errors.append("the final gate failed: write at least one fix task (kind 'fix'), or list a hidden test "
                      "that contradicts the spec in suspect_hidden_tests"
                      + (", or decide in triage that a bug is not a bug" if book is not None else ""))
    if output.tasks:
        errors += validate_fix_tasks(output.tasks, existing)
    return errors


def run_fixer(client: LLMClient, store: RunStore, config: FactoryConfig, *, repo: Path, cycle: int,
              spec_text: str, acceptance_text: str, existing: Sequence[Task], failures: str,
              failed_tasks: str, repo_map_text: str, env: Mapping[str, str],
              events: EventWriter | None = None, failing_hidden: Sequence[str] = (),
              book: BugBook | None = None, other_failures: bool = True,
              transcript_ident: str | None = None) -> AgentOutcome:
    plan_so_far = "\n".join(f"{t.id} [{t.kind}] {t.title} (check: {t.check})" for t in existing)
    return run_role(
        client=client, store=store, config=config, role="fixer",
        model=config.model_for_role("fixer"), output_model=FixerOutput,
        template_vars={
            "spec": spec_text, "acceptance": acceptance_text, "plan_so_far": plan_so_far,
            "failures": failures, "failed_and_skipped_tasks": failed_tasks or "none",
            "repo_map": repo_map_text,
            "bugs": bugbook.triage_text(book) if book is not None else "none",
        },
        workdir=repo, write_base=None, env=env, transcript_ident=transcript_ident or f"cycle-{cycle}",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=lambda out: validate_fixer_output(  # type: ignore[arg-type]
            out, existing, failing_hidden, book, other_failures),
    )
