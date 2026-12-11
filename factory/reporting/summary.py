"""``decisions.md`` and ``summary.md`` writers (SPEC §6.13).

``decisions.md`` is an append-only trail written by station code (never by an
agent) from agent ``assumptions`` and ``notes`` and from answered questions.
``summary.md`` is the run's final report; it aggregates per-role token and cost
totals from ``events.jsonl`` so the numbers match what actually billed.
"""

from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path

from factory.events import read_events
from factory.models import Acceptance, AcceptanceCriterion, RunState
from factory.runstore import RunStore

PR_PLACEHOLDER = "none (local run)"


def _hhmm(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%H:%M")


def append_decision(store: RunStore, who: str, decision: str, reason: str,
                    now: datetime | None = None) -> None:
    """Append one ``- [HH:MM] <station/task>: <decision> — because <reason>`` line."""
    line = f"- [{_hhmm(now)}] {who}: {decision} — because {reason}\n"
    path = Path(store.decisions_md)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def append_assumptions(store: RunStore, who: str, assumptions: Iterable[str],
                       now: datetime | None = None) -> None:
    for assumption in assumptions:
        append_decision(store, who, assumption, "the ticket left it open (assumption)", now)


# --- per-role cost from events --------------------------------------------


def role_costs(store: RunStore) -> dict[str, dict[str, float]]:
    """Per-role ``{tokens_in, tokens_out, cost_usd}`` from ``model_call`` events."""
    totals: dict[str, dict[str, float]] = {}
    for event in read_events(store.events_jsonl):
        if event.type != "model_call" or not event.role:
            continue
        acc = totals.setdefault(event.role, {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0})
        acc["tokens_in"] += event.tokens_in or 0
        acc["tokens_out"] += event.tokens_out or 0
        acc["cost_usd"] += event.cost_usd or 0.0
    return totals


# --- summary.md ------------------------------------------------------------


def write_summary(
    store: RunStore,
    state: RunState,
    criteria: Acceptance | Sequence[AcceptanceCriterion],
    *,
    minutes: float,
    pr_url: str | None = None,
    code_location: str | None = None,
    open_issues: Sequence[str] = (),
) -> None:
    """Write ``summary.md`` (§6.13)."""
    if isinstance(criteria, Acceptance):
        criteria = criteria.criteria
    text = _render(store, state, criteria, minutes=minutes, pr_url=pr_url, open_issues=open_issues,
                   code_location=code_location)
    Path(store.summary_md).write_text(text, encoding="utf-8")


def _render(store, state, criteria, *, minutes, pr_url, open_issues, code_location=None) -> str:
    merged = [t for t in state.tasks if t.status == "merged"]
    failed = [t for t in state.tasks if t.status == "failed"]
    skipped = [t for t in state.tasks if t.status == "skipped"]
    covers = _plan_covers(store)
    covered = {ac for t in merged for ac in covers.get(t.id, [])}

    lines: list[str] = [f"# Summary — {state.run_id}", ""]
    lines += ["## Outcome", _outcome(state, failed, skipped), ""]

    lines += ["## What was built"]
    for c in criteria:
        if c.type == "non_functional":
            continue
        mark = "✅" if c.id in covered else "❌"
        lines.append(f"- {mark} {c.id}: {c.statement}")
    lines.append("")

    lines += ["## Tests"]
    lines.append(
        f"- baseline: {state.tests.baseline_passing} passing; "
        f"final: {state.tests.passing} of {state.tests.total} passing"
    )
    lines.append(f"- hidden tests: {state.hidden.passing} of {state.hidden.total} (M5 adds hidden tests)")
    lines.append("")
    lines += _qa_section(store)
    lines += _bugs_section(store)

    lines += ["## Commits and PR link"]
    lines.append(f"- commits on the run branch: {state.commits}")
    lines.append(f"- one commit per completed task: {', '.join(t.id for t in merged) or 'none'}")
    lines.append(f"- PR: {pr_url or PR_PLACEHOLDER}")
    if code_location:
        lines.append(f"- code: {code_location}")
    lines.append("")

    lines += ["## Tokens, cost, minutes (per role)"]
    costs = role_costs(store)
    for role, acc in sorted(costs.items()):
        lines.append(
            f"- {role}: {int(acc['tokens_in'])} in / {int(acc['tokens_out'])} out, "
            f"${acc['cost_usd']:.2f}"
        )
    lines.append(
        f"- total: {state.tokens.in_} in / {state.tokens.out} out, "
        f"${state.cost_usd:.2f}, {minutes:.1f} min"
    )
    lines.append("")

    lines += ["## Decisions and assumptions"]
    decisions = Path(store.decisions_md)
    lines.append(decisions.read_text(encoding="utf-8").rstrip() if decisions.exists() else "- none recorded")
    lines.append("")

    lines += ["## Open issues"]
    issues = list(open_issues)
    issues += [f"task {t.id} failed: {t.title}" for t in failed]
    issues += [f"task {t.id} skipped (a dependency failed): {t.title}" for t in skipped]
    lines += [f"- {i}" for i in issues] if issues else ["- none"]
    lines.append("")
    return "\n".join(lines)


def _plan_covers(store: RunStore) -> dict[str, list[str]]:
    """``{task_id: covers}`` from plan.json (TaskState does not carry ``covers``)."""
    from factory.models import Plan

    plan_path = Path(store.plan_json)
    if not plan_path.exists():
        return {}
    plan = Plan.model_validate_json(plan_path.read_text(encoding="utf-8"))
    return {task.id: task.covers for task in plan.tasks}


def _outcome(state: RunState, failed, skipped) -> str:
    if state.phase == "done" and not failed and not skipped:
        return "Completed: every task built, gated and merged."
    if state.phase == "done":
        return f"Completed with {len(failed)} failed and {len(skipped)} skipped task(s)."
    if state.phase == "partial":
        return ("Partial: merged work handed over with a PR, but not every check passed "
                "(build, existing tests and secrets did pass); see Open issues.")
    if state.phase == "stopped":
        return "Stopped by the operator; resumable with `factory run --resume`."
    if state.phase == "failed":
        return "Ended as failed; see Open issues."
    return f"Ended in phase {state.phase}."


def _qa_section(store: RunStore) -> list[str]:
    """The latest QA pass (§23.30): one line per criterion with its evidence."""
    from factory.models import QAReport

    reports = sorted((Path(store.run_dir) / "qa").glob("qa-*.json"),
                     key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 0)
    if not reports:
        return []
    try:
        report = QAReport.model_validate_json(reports[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    marks = {"pass": "✅", "fail": "❌", "not_testable": "➖"}
    lines = [f"## QA verification (black-box, pass {report.cycle})"]
    if report.status != "done":
        lines.append(f"- QA did not finish: {report.note or report.status}")
    for r in report.results:
        seen = f" — observed {r.observed}" if r.observed else (f" — {r.reason}" if r.reason else "")
        cited = f" ({', '.join(r.evidence)})" if r.evidence else ""
        lines.append(f"- {marks[r.verdict]} {r.id} {r.verdict}: expected {r.expected}{seen}{cited}")
    lines.append(f"- evidence: qa/{reports[-1].name} ({len(report.evidence)} recorded actions)")
    lines.append("")
    return lines


def _bugs_section(store: RunStore) -> list[str]:
    """The bug book (§11.9): each bug's status and the latest step of its history."""
    from factory.models import BugBook

    path = Path(store.run_dir) / "bugs.json"
    if not path.is_file():
        return []
    try:
        book = BugBook.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not book.bugs:
        return []
    lines = ["## Bugs"]
    for b in book.bugs:
        last = b.history[-1] if b.history else None
        step = f" — last: {last.who} {last.action}" + (f" ({last.note[:160]})" if last and last.note else "") if last else ""
        lines.append(f"- {b.id} {b.criterion} **{b.status}**: expected {b.expected[:120]}; actual {b.actual[:120]}{step}")
    lines.append("")
    return lines
