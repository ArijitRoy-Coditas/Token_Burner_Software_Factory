"""Analyst station (SPEC §5.1 station 3, FR-3).

Runs the Analyst agent (read-only on ``repo/``) and writes ``spec.md``,
``acceptance.json`` and ``decisions.md``. Two code-owned steps wrap the agent:
the source-quote substring check (§6.3, with up to two repairs) and appending
``AC-0`` (existing behaviour keeps working), which only code may add. A
``blocking_question`` is handled by the orchestrator via the questions stub (§16);
the Analyst's spec already reflects its recommended default, so the run proceeds.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.llm.client import LLMClient
from factory.models import (
    Acceptance,
    AcceptanceCriterion,
    AnalystOutput,
    check_source_quotes,
    normalise_whitespace,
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


def ticket_source_index(ticket: str) -> dict[str, str]:
    """Map short references to exact bounded ticket sentences or lines."""
    if len(ticket) > 16000:
        return {}
    spans = [p.strip() for p in re.split(r"(?<=[.!?。！？])\s+|[\r\n]+", ticket) if p.strip()]
    if len(spans) > 64 or any(len(span) > 1600 for span in spans):
        return {}
    return {f"@S{i}": span for i, span in enumerate(spans, 1)}


def resolve_indexed_quotes(criteria: list[AcceptanceCriterion], index: Mapping[str, str],
                           ticket: str = "") -> list[AcceptanceCriterion]:
    """Resolve valid IDs or a short consecutive sequence that is a literal span."""
    resolved = []
    for c in criteria:
        quote = c.source_quote or ""
        source = index.get(quote)
        ids = quote.split()
        if (source is None and ticket and 2 <= len(ids) <= 4 and all(ref in index for ref in ids)
            and all(int(b[2:]) == int(a[2:]) + 1 for a, b in zip(ids, ids[1:]))):
            pattern = r"\s+".join(re.escape(index[ref]) for ref in ids)
            match = re.search(pattern, ticket)
            if match:
                source = match.group()
        resolved.append(c.model_copy(update={"source_quote": source}) if source is not None else c)
    return resolved


def restore_unambiguous_ticket_case(criteria: list[AcceptanceCriterion], ticket: str) -> list[AcceptanceCriterion]:
    """Copy the literal source for a unique capitalization-only mismatch.

    Whitespace follows the existing quote policy. Never repair different words,
    punctuation, or ambiguity; the exact substring validator still runs on
    the resulting evidence before it is saved.
    """
    source = normalise_whitespace(ticket)
    if len(source) > 32000:
        return criteria
    out = []
    for criterion in criteria:
        quote = normalise_whitespace(criterion.source_quote or "")
        if 3 <= len(quote.split()) and len(quote) <= 1000 and quote not in source:
            matches = re.finditer(re.escape(quote), source, re.IGNORECASE | re.ASCII)
            first = next(matches, None)
            if first and next(matches, None) is None:
                criterion = criterion.model_copy(update={"source_quote": first.group()})
        out.append(criterion)
    return out


_MD_LINK = re.compile(r"\[([^\]\n]+)\]\([^)\s]+\)")
_MD_MARKS = re.compile(r"`+|\*\*|__")


def _strip_markdown(text: str) -> tuple[str, list[int]]:
    """``text`` without inline code ticks, bold marks and link targets
    (``[cli.py](https://…)`` → ``cli.py``), and for each kept character its
    index in ``text``. Single ``*``/``_`` stay: identifiers use them."""
    keep: list[int] = []
    i = 0
    while i < len(text):
        link = _MD_LINK.match(text, i)
        if link:
            keep.extend(range(link.start(1), link.end(1)))
            i = link.end()
            continue
        mark = _MD_MARKS.match(text, i)
        if mark:
            i = mark.end()
            continue
        keep.append(i)
        i += 1
    return "".join(text[k] for k in keep), keep


def restore_markdown_quote(criteria: list[AcceptanceCriterion], ticket: str) -> list[AcceptanceCriterion]:
    """Copy the literal ticket span for a quote that differs from it only by
    markdown formatting (a GitHub issue's backticks and links, §23.42).

    The quote must match exactly one place in the ticket with formatting removed
    on both sides. Words, punctuation and case must already agree; the strict
    substring validator still runs on the restored span.
    """
    source = normalise_whitespace(ticket)
    if len(source) > 32000:
        return criteria
    plain, where = _strip_markdown(source)
    out = []
    for criterion in criteria:
        quote = normalise_whitespace(criterion.source_quote or "")
        if 2 <= len(quote.split()) and len(quote) <= 1000 and quote not in source:
            bare = normalise_whitespace(_strip_markdown(quote)[0])
            first = plain.find(bare) if bare else -1
            if first >= 0 and plain.find(bare, first + 1) < 0:
                literal = source[where[first]:where[first + len(bare) - 1] + 1]
                literal = _close_marks(source, where[first], literal)
                criterion = criterion.model_copy(update={"source_quote": literal})
        out.append(criterion)
    return out


def _close_marks(source: str, start: int, literal: str) -> str:
    """Widen a span that starts or ends inside inline code to its ticks, so the
    quote reads as it does in the ticket (`` `main` `` rather than `` main` ``)."""
    end = start + len(literal)
    if source.count("`", 0, start) % 2 == 1:  # starts inside code: take the opening tick
        start = source.rfind("`", 0, start)
    if source.count("`", start, end) % 2 == 1:  # ends inside code: take the closing tick
        close = source.find("`", end)
        if close >= 0:
            end = close + 1
    return source[start:end]


def quote_repair_feedback(criteria: list[AcceptanceCriterion], ticket: str) -> list[str]:
    """Retain strict validation and supply a bounded, literal repair hint.

    Match word windows only to choose a hint; the candidate is copied from the
    original ticket and never used to accept or alter the model's output.
    """
    errors = check_source_quotes(criteria, ticket)
    if not errors:
        return errors
    ticket_words = list(re.finditer(r"\S+", ticket[:16000]))
    terms = [m.group().casefold() for m in ticket_words]
    locations: dict[str, list[int]] = {}
    for i, term in enumerate(terms):
        locations.setdefault(term, []).append(i)
    by_id = {c.id: c.source_quote for c in criteria}
    for i, error in enumerate(errors):
        quote = by_id.get(error.partition(":")[0]) or ""
        q = normalise_whitespace(quote[:1000]).casefold().split()[:64]
        for n in range(min(8, len(q)), 2, -1):
            candidates = set()
            for a in range(len(q) - n + 1):
                for b in locations.get(q[a], ()):
                    if terms[b:b+n] == q[a:a+n]:
                        candidates.add(ticket[ticket_words[b].start():ticket_words[b+n-1].end()])
            if len(candidates) == 1:
                errors[i] = error + f". Literal ticket excerpt to consider for this criterion: {next(iter(candidates))!r}"
                break
            if candidates:
                break  # equal-scoring excerpts are ambiguous; do not guess
    return errors


_SPEC_VERIFY_LINE = re.compile(r"^\s*(?:[-+*]\s+)?\**how_to_verify(?:\**:|:\**)", re.IGNORECASE)


def spec_without_generated_verification(spec: str) -> str:
    """Keep required prose; omit explicit model-generated test-example lines."""
    return "\n".join(line for line in spec.split("\n") if not _SPEC_VERIFY_LINE.match(line))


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
    index = ticket_source_index(problem) if config.roles.analyst and config.roles.analyst.indexed_sources else {}
    index_text = json.dumps(index, ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e") if index else ""

    def validate(output: AnalystOutput) -> list[str]:  # type: ignore[override]
        output.acceptance = resolve_indexed_quotes(list(output.acceptance), index, problem)
        output.acceptance = restore_unambiguous_ticket_case(list(output.acceptance), problem)
        output.acceptance = restore_markdown_quote(list(output.acceptance), problem)
        errors = quote_repair_feedback(list(output.acceptance), problem)
        if errors and index:
            errors.append("Choose the relevant valid source ID from the supplied index for each rejected quote.")
        return errors

    outcome = run_role(
        client=client, store=store, config=config, role="analyst",
        model=config.model_for_role("analyst"), output_model=AnalystOutput,
        template_vars={"ticket": problem, "repo_map": repo_map_text, "source_index": index_text},
        workdir=repo, write_base=None, env=env, transcript_ident="analyst",
        max_steps=config.limits.agent_max_steps, events=events,
        extra_validate=validate,  # type: ignore[arg-type]
        finish_only_repair=True,
    )
    if outcome.output is None:
        return outcome
    out: AnalystOutput = outcome.output  # type: ignore[assignment]

    spec = spec_without_generated_verification(out.spec_md) if index else out.spec_md
    atomic_write_text(Path(store.spec_md), spec.rstrip() + "\n")
    acceptance = Acceptance(criteria=[*out.acceptance, AC0])
    atomic_write_json(Path(store.acceptance_json), acceptance)
    append_assumptions(store, "analyst", out.assumptions)
    return outcome
