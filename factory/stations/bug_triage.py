"""After the developer's triage (SPEC §11.9): QA answers each "not a bug" once, the
BA rules on disagreements and on "needs BA", and the book is updated. Both jobs
are finish-only and see the ticket, never the code. Each bug gets at most one QA
answer and one BA ruling per run, so a dispute cannot bounce back and forth.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass

from factory import bugs as bugbook
from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.llm.client import LLMClient
from factory.models import AcceptanceCriterion, BAOutput, Bug, BugBook, QAReviewOutput, TriageDecision
from factory.runstore import RunStore
from factory.stations.agents import AgentOutcome, run_role

QUOTE_MAX_CHARS = 400


@dataclass
class TriageResult:
    outcomes: list[AgentOutcome]  # every model job run here (for token accounting)
    must_fix: list[Bug]  # bugs the BA ruled real that still have no fix task


def _bug_text(bug: Bug) -> str:
    return json.dumps({"id": bug.id, "criterion": bug.criterion, "expected": bug.expected, "actual": bug.actual},
                      indent=2)


def _criterion(criteria: Sequence[AcceptanceCriterion], ac: str) -> str:
    c = next((c for c in criteria if c.id == ac), None)
    return c.model_dump_json(include={"id", "type", "statement", "source_quote"}) if c else ac


def _ba(client, store, config, bug, ticket, criteria, developer, qa, events) -> AgentOutcome:
    norm = " ".join(ticket.split())

    def validate(out: BAOutput) -> list[str]:
        quote = " ".join(out.ticket_quote.split())
        if quote and quote not in norm:
            return ["ticket_quote must be copied exactly from the ticket (or left empty if the ticket is silent)"]
        return []

    return run_role(
        client=client, store=store, config=config, role="ba", model=config.model_for_role("analyst"),
        output_model=BAOutput,
        template_vars={"ticket": ticket, "criterion": _criterion(criteria, bug.criterion), "bug": _bug_text(bug),
                       "developer": developer or "(no comment)", "qa": qa or "(no comment)"},
        workdir=store.run_dir, write_base=None, env={}, transcript_ident=bug.id.lower(),
        max_steps=4, events=events, finish_only=True,
        extra_validate=validate,  # type: ignore[arg-type]
    )


def _qa_review(client, store, config, bug, ticket, criteria, developer, events) -> AgentOutcome:
    return run_role(
        client=client, store=store, config=config, role="qa_review", model=config.qa_model(),
        output_model=QAReviewOutput,
        template_vars={"ticket": ticket, "criterion": _criterion(criteria, bug.criterion), "bug": _bug_text(bug),
                       "developer": developer},
        workdir=store.run_dir, write_base=None, env={}, transcript_ident=bug.id.lower(),
        max_steps=4, events=events, finish_only=True,
    )


def _rule(book_bug: Bug, ruling: BAOutput | None, must_fix: list[Bug]) -> None:
    if ruling is None:  # the BA could not answer: keep it a bug (fail safe), the developer must fix
        book_bug.ba_ruled = True
        book_bug.status = "open"
        bugbook.log(book_bug, "ba", "no ruling; treated as a bug", "the BA job produced no valid answer")
        must_fix.append(book_bug)
        return
    quote = f' (ticket: "{ruling.ticket_quote[:QUOTE_MAX_CHARS]}")' if ruling.ticket_quote else ""
    book_bug.ba_ruled = True
    if ruling.decision == "not_a_bug":
        book_bug.status = "not_a_bug"
        bugbook.log(book_bug, "ba", "ruled not a bug (final)", ruling.reason + quote)
    else:
        book_bug.status = "open"
        bugbook.log(book_bug, "ba", "ruled a bug (final)", ruling.reason + quote)
        must_fix.append(book_bug)


def apply_triage(client: LLMClient, store: RunStore, config: FactoryConfig, book: BugBook,
                 decisions: Sequence[TriageDecision], *, ticket: str, criteria: Sequence[AcceptanceCriterion],
                 events: EventWriter | None = None) -> TriageResult:
    """Record the developer's decisions and resolve the disputes they open."""
    bugs = bugbook.by_id(book)
    outcomes: list[AgentOutcome] = []
    must_fix: list[Bug] = []
    for d in decisions:
        bug = bugs.get(d.bug)
        if bug is None or bug.status not in bugbook.ACTIVE:
            continue
        if d.decision == "accept":
            bug.status, bug.task = "accepted", d.task
            bugbook.log(bug, "developer", f"accepted; fix task {d.task}", d.reason)
        elif d.decision == "not_a_bug" and not bug.qa_reviewed:
            bugbook.log(bug, "developer", "says not a bug", d.reason)
            review = _qa_review(client, store, config, bug, ticket, criteria, d.reason, events)
            outcomes.append(review)
            bug.qa_reviewed = True
            answer: QAReviewOutput | None = review.output  # type: ignore[assignment]
            if answer is not None and answer.agree:
                bug.status = "not_a_bug"
                bugbook.log(bug, "qa", "agreed: not a bug", answer.reason)
                continue
            qa_note = answer.reason if answer is not None else "QA gave no valid answer"
            bugbook.log(bug, "qa", "disagreed; the BA decides", qa_note)
            ruling = _ba(client, store, config, bug, ticket, criteria, d.reason, qa_note, events)
            outcomes.append(ruling)
            _rule(bug, ruling.output, must_fix)  # type: ignore[arg-type]
        else:  # needs_ba, or a second "not a bug" after QA already answered: the BA decides
            bugbook.log(bug, "developer", "asked the BA to decide", d.reason)
            ruling = _ba(client, store, config, bug, ticket, criteria, d.reason, "", events)
            outcomes.append(ruling)
            _rule(bug, ruling.output, must_fix)  # type: ignore[arg-type]
    return TriageResult(outcomes=outcomes, must_fix=must_fix)


def validate_triage(decisions: Sequence[TriageDecision], book: BugBook, task_ids: set[str]) -> list[str]:
    """Repair messages for the developer's triage (empty = ok)."""
    errors: list[str] = []
    bugs = bugbook.by_id(book)
    wanted = {b.id for b in bugbook.active(book)}
    seen: set[str] = set()
    for d in decisions:
        bug = bugs.get(d.bug)
        if bug is None or d.bug not in wanted:
            errors.append(f"{d.bug}: not a bug waiting for triage; triage only {', '.join(sorted(wanted)) or 'none'}")
            continue
        if d.bug in seen:
            errors.append(f"{d.bug}: one decision per bug")
        seen.add(d.bug)
        if d.decision == "accept" and (not d.task or d.task not in task_ids):
            errors.append(f"{d.bug}: an accepted bug needs the id of the fix task you wrote for it in 'task'")
        if d.decision != "accept" and not d.reason.strip():
            errors.append(f"{d.bug}: say why in 'reason'")
        if d.decision != "accept" and bug.ba_ruled:
            errors.append(f"{d.bug}: the BA ruled this is a bug (final); accept it and write a fix task")
    missing = sorted(wanted - seen)
    if missing:
        errors.append("decide every bug in triage (accept, not_a_bug or needs_ba); missing: " + ", ".join(missing))
    return errors
