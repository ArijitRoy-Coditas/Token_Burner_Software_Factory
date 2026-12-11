"""QA station (SPEC §11.8, §23.30): check the finished app against every
acceptance criterion by using it, with evidence recorded by code.

Runs in the final gate's ``gate/`` worktree (the merged run branch) after build,
tests and the ratchet. The agent never reads source: its only tools start the
app, send HTTP requests to it, or call a project function (``tools/qa.py``).
Each checking action states its criterion and expectation before it runs, and
code records the real output as ``E<n>``. The finish is accepted only when it
gives a verdict for every api/logic criterion, cites evidence made for that
criterion, and copies ``observed`` from that evidence (station repairs
otherwise). The verdicts become the ``qa`` row of the final gate.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.llm.client import LLMClient
from factory.models import Acceptance, Commands, GateCheck, QAEvidence, QAOutput, QAReport, QAVerdict
from factory.runstore import RunStore, atomic_write_json
from factory.stations.agents import AgentOutcome, run_role
from factory.tools.qa import QASession

QA_KICKOFF = ("Begin now. You cannot read files: test the finished software as a user. First start the app "
              "with start_app (or, for a library with no app, use call_function), then check each acceptance "
              "criterion, and call finish with your verdicts.")
REQUIRED_TYPES = ("api", "logic")
CHECKED_TYPES = ("api", "logic", "ui")
FILES_MAX = 60
ROW_DETAIL_CHARS = 300
_NOISE = re.compile(r"[\s'\"`]+")


@dataclass
class QARun:
    outcome: AgentOutcome | None
    report: QAReport
    row: GateCheck


def qa_report_path(store: RunStore, cycle: int) -> Path:
    return store.run_dir / "qa" / f"qa-{cycle}.json"


def latest_qa_report(store: RunStore) -> Path | None:
    reports = sorted((store.run_dir / "qa").glob("qa-*.json"),
                     key=lambda p: int(p.stem.split("-")[1]) if p.stem.split("-")[1].isdigit() else 0)
    return reports[-1] if reports else None


def _norm(text: str) -> str:
    return _NOISE.sub("", text).lower()


_BROKEN = re.compile(r"^(?:failed:|no response|no result|timed out|HTTP 5\d\d\b)", re.IGNORECASE)


def broken(evidence: QAEvidence) -> bool:
    """The action shows a crash, not behaviour: no response, a 5xx, a timeout, a failed start."""
    return bool(_BROKEN.match(evidence.output.strip()))


def grounded(observed: str, cited: Sequence[QAEvidence]) -> list[str]:
    """Parts of ``observed`` (split on ';' or '|') not found in the cited outputs."""
    haystack = _norm(" ".join(f"{e.request} {e.output}" for e in cited))
    parts = [p.strip() for p in re.split(r"[;|]", observed) if p.strip()]
    return [p for p in parts if _norm(p) not in haystack]


def validate_qa_output(output: QAOutput, required: Sequence[str], known: Sequence[str],
                       evidence: Sequence[QAEvidence]) -> list[str]:
    """Repair messages for a QA finish (empty = ok)."""
    errors: list[str] = []
    by_id = {e.id: e for e in evidence}
    seen: set[str] = set()
    for r in output.results:
        if r.id not in known:
            errors.append(f"{r.id}: not an acceptance criterion of this ticket")
            continue
        if r.id in seen:
            errors.append(f"{r.id}: give one verdict per criterion")
        seen.add(r.id)
        if r.verdict == "not_testable":
            if not r.reason.strip():
                errors.append(f"{r.id}: not_testable needs a reason")
            continue
        if not r.evidence:
            errors.append(f"{r.id}: cite the ids (E1, E2, …) of the actions that show the result")
            continue
        unknown = [e for e in r.evidence if e not in by_id]
        if unknown:
            errors.append(f"{r.id}: no such evidence {', '.join(unknown)}; cite ids from your tool results")
        cited = [by_id[e] for e in r.evidence if e in by_id]
        if cited and not any(e.criterion == r.id for e in cited):
            errors.append(f"{r.id}: none of the cited actions was made for {r.id}; run a check with "
                          f"criterion {r.id} (expectation first) and cite it")
        own = [e for e in cited if e.criterion == r.id]
        if r.verdict == "pass" and own and all(broken(e) for e in own):
            errors.append(f"{r.id}: a pass needs evidence that shows the required behaviour, but every action you "
                          f"cite for {r.id} shows an error ({', '.join(e.id for e in own)}); re-check it or mark it fail")
    absent = [ac for ac in required if ac not in seen]
    if absent:
        errors.append("give a verdict for every api and logic criterion; missing: " + ", ".join(absent))
    return errors


def qa_row(report: QAReport, required: Sequence[str], waived: Iterable[str] = ()) -> GateCheck:
    """The final-gate ``qa`` row: passes only when every required criterion passed
    and no criterion failed (a not_testable ui criterion does not fail it).
    ``waived`` criteria were ruled "not a bug" (§11.9) and never fail it."""
    waived = set(waived)
    if report.status != "done":
        return GateCheck(name="qa", passed=False, output_tail=f"QA did not finish: {report.note or report.status}")
    by_id = {e.id: e for e in report.evidence}
    verdicts = {r.id: r for r in report.results}
    lines: list[str] = []
    for ac in required:
        if ac not in verdicts and ac not in waived:
            lines.append(f"{ac} NOT CHECKED")
    for r in report.results:
        if r.verdict == "pass" or r.id in waived or (r.verdict == "not_testable" and r.id not in required):
            continue
        lines.append(_issue_line(r, by_id))
    passing = sum(r.verdict == "pass" for r in report.results)
    return GateCheck(name="qa", passed=not lines, passing=passing, total=len(report.results),
                     output_tail="\n".join(lines) or None)


def _issue_line(r: QAVerdict, by_id: Mapping[str, QAEvidence]) -> str:
    head = f"{r.id} {r.verdict.upper()}: expected {r.expected}"
    tail = f"; observed {r.observed}" if r.observed else ""
    why = f"; {r.reason}" if r.reason else ""
    shown = [f"  {e.id}: {e.request} -> {e.output}"[:ROW_DETAIL_CHARS] for i in r.evidence if (e := by_id.get(i))]
    return "\n".join([head + tail + why, *shown])


def run_qa(client: LLMClient, store: RunStore, config: FactoryConfig, *, workdir: Path, env: Mapping[str, str],
           commands: Commands, acceptance: Acceptance, ticket_text: str, cycle: int,
           git_env: Mapping[str, str], events: EventWriter | None = None, bugs_text: str = "none",
           waived: frozenset[str] = frozenset()) -> QARun:
    """One QA pass on the merged tree in ``workdir``; writes ``qa/qa-<cycle>.json``."""
    criteria = [c for c in acceptance.criteria if c.type in CHECKED_TYPES]
    required = [c.id for c in criteria if c.type in REQUIRED_TYPES]
    known = [c.id for c in criteria]
    listed = run_git(workdir, ["ls-files"], git_env).stdout.splitlines()
    session = QASession(workdir=workdir, env=env, configured_start=commands.start,
                        start_timeout_s=float(config.qa.start_timeout_seconds),
                        request_timeout_s=float(config.qa.request_timeout_seconds),
                        project_files=frozenset(listed))
    files = "\n".join(listed[:FILES_MAX]) + (f"\n… {len(listed) - FILES_MAX} more" if len(listed) > FILES_MAX else "")
    shown = json.dumps([{"id": c.id, "type": c.type, "statement": c.statement, "ticket_quote": c.source_quote}
                        for c in criteria], indent=2)
    try:
        outcome = run_role(
            client=client, store=store, config=config, role="qa", model=config.qa_model(), output_model=QAOutput,
            template_vars={"ticket": ticket_text, "acceptance": shown, "files": files or "(none)",
                           "start_command": commands.start or "none", "bugs": bugs_text},
            workdir=workdir, write_base=None, env=env, transcript_ident=f"cycle-{cycle}",
            max_steps=config.qa.max_steps, events=events, qa_session=session, kickoff=QA_KICKOFF,
            extra_validate=lambda out: validate_qa_output(out, required, known, session.evidence),  # type: ignore[arg-type]
        )
    finally:
        session.stop()
    output: QAOutput | None = outcome.output  # type: ignore[assignment]
    if output is None:
        report = QAReport(cycle=cycle, evidence=session.evidence, status="invalid",
                          note=outcome.result.error or outcome.result.status)
    else:
        report = QAReport(cycle=cycle, results=output.results, evidence=session.evidence, note=output.notes[:1000])
    path = qa_report_path(store, cycle)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, report)
    row = qa_row(report, required, waived)
    if events is not None:
        events.emit("gate_result", station="qa", role="qa",
                    detail={"qa": True, "passed": row.passed, "passing": row.passing, "total": row.total})
    return QARun(outcome=outcome, report=report, row=row)
