"""The run's bug book (SPEC §11.9): QA files bugs, the developer triages them, the
BA rules on disputes, the Builder fixes, QA retests. All state lives in
``runs/<id>/bugs.json`` and only factory code writes it; agents only answer.

Life of a bug, and why it cannot loop forever:

- **open**: QA found a criterion not met (a ``fail`` verdict, or a required one it
  could not verify). One active bug per criterion: a later failing pass adds
  evidence to it instead of filing a duplicate.
- **accepted**: the developer (Fixer) accepted it and named a fix task. If that
  task fails, the bug goes back to **open** and counts as a reopen.
- **fixed**: its fix task merged. The next QA pass is its retest:
  **retest_passed** (closed) or **reopened** (with the new evidence).
- **not_a_bug** (closed): the developer said so and QA agreed, or the BA ruled
  so. That criterion is waived for the gate and never filed again in this run.
  QA answers a "not a bug" once; the BA rules once and the ruling is final; a
  bug the BA ruled a bug can only be accepted.
- **wont_fix** (closed): reopened more than ``qa.max_reopens`` times. Reported,
  never triaged again.

Every pass is bounded by ``final_gate_max_cycles`` and the run budget.
"""

from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path

from factory.models import BUG_CLOSED, Bug, BugBook, BugEvent, QAEvidence, QAReport
from factory.runstore import RunStore, atomic_write_json, read_model_or_none

ACTIVE = ("open", "reopened")  # waiting for the developer's triage
ACTUAL_MAX_CHARS = 600


def bugs_path(store: RunStore) -> Path:
    return store.run_dir / "bugs.json"


def load(store: RunStore) -> BugBook:
    return read_model_or_none(bugs_path(store), BugBook) or BugBook()


def save(store: RunStore, book: BugBook) -> None:
    atomic_write_json(bugs_path(store), book)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def log(bug: Bug, who: str, action: str, note: str = "") -> None:
    bug.history.append(BugEvent(ts=_now(), who=who, action=action, note=note[:600]))  # type: ignore[arg-type]


def by_id(book: BugBook) -> dict[str, Bug]:
    return {b.id: b for b in book.bugs}


def waived(book: BugBook) -> set[str]:
    """Criteria ruled "not a bug": the QA row does not fail on them."""
    return {b.criterion for b in book.bugs if b.status == "not_a_bug"}


def active(book: BugBook) -> list[Bug]:
    return [b for b in book.bugs if b.status in ACTIVE]


def open_bugs(book: BugBook) -> list[Bug]:
    return [b for b in book.bugs if b.status not in BUG_CLOSED]


def _current(book: BugBook, criterion: str) -> Bug | None:
    return next((b for b in reversed(book.bugs) if b.criterion == criterion and b.status not in BUG_CLOSED), None)


def _actual(observed: str, reason: str, evidence: Sequence[QAEvidence]) -> str:
    lead = observed or reason
    shown = "; ".join(f"{e.id}: {e.request} -> {e.output}" for e in evidence)
    return (f"{lead} | {shown}" if lead and shown else lead or shown)[:ACTUAL_MAX_CHARS]


def sync_from_qa(book: BugBook, report: QAReport, statements: dict[str, str], required: Iterable[str],
                 max_reopens: int) -> list[str]:
    """Apply one QA pass to the book: retests, reopens and new bugs. Returns notes."""
    notes: list[str] = []
    if report.status != "done":
        return notes
    evidence = {e.id: e for e in report.evidence}
    required = set(required)
    required -= report.left_to_gates(required, statements)  # about the change: the gates check it (§23.43)
    ruled_out = waived(book)
    for r in report.results:
        cited = [evidence[i] for i in r.evidence if i in evidence]
        bug = _current(book, r.id)
        failing = r.verdict == "fail" or (r.verdict == "not_testable" and r.id in required)
        if not failing:
            if bug is not None and r.verdict == "pass":
                was = bug.status
                bug.status = "retest_passed"
                log(bug, "qa", "retest passed" if was == "fixed" else "passed on retest",
                    f"QA pass {report.cycle}: {r.observed or 'criterion met'} ({', '.join(r.evidence)})")
                notes.append(f"{bug.id} {r.id}: retest passed")
            continue
        if r.id in ruled_out:
            notes.append(f"{r.id}: still differs from QA's expectation, but it was ruled not a bug")
            continue
        actual = _actual(r.observed, r.reason, cited)
        if bug is None:
            bug = Bug(id=f"BUG-{len(book.bugs) + 1}", criterion=r.id, title=statements.get(r.id, r.id)[:200],
                      expected=r.expected, actual=actual, evidence=cited, found_in=report.cycle)
            log(bug, "qa", "filed" if r.verdict == "fail" else "filed (could not verify)",
                f"QA pass {report.cycle}: expected {r.expected}; actual {actual}")
            book.bugs.append(bug)
            notes.append(f"{bug.id} {r.id}: filed")
            continue
        bug.actual, bug.evidence = actual, cited or bug.evidence
        if bug.status == "fixed":
            bug.reopens += 1
            if bug.reopens > max_reopens:
                bug.status = "wont_fix"
                log(bug, "qa", "retest failed; closed as won't fix in this run",
                    f"reopened {bug.reopens} times (limit {max_reopens}); actual {actual}")
                notes.append(f"{bug.id} {r.id}: retest failed again; won't fix in this run")
            else:
                bug.status = "reopened"
                log(bug, "qa", "retest failed; reopened", f"QA pass {report.cycle}: actual {actual}")
                notes.append(f"{bug.id} {r.id}: reopened")
        else:
            log(bug, "qa", "still failing", f"QA pass {report.cycle}: actual {actual}")
    return notes


def fix_failed(book: BugBook, task_id: str, reason: str, max_reopens: int) -> list[Bug]:
    """A fix task failed: its accepted bugs go back to the developer (a reopen)."""
    touched = []
    for bug in book.bugs:
        if bug.task == task_id and bug.status == "accepted":
            bug.reopens += 1
            bug.task = None
            if bug.reopens > max_reopens:
                bug.status = "wont_fix"
                log(bug, "factory", f"fix task {task_id} failed; closed as won't fix in this run", reason)
            else:
                bug.status = "open"
                log(bug, "factory", f"fix task {task_id} failed; back to the developer", reason)
            touched.append(bug)
    return touched


def mark_fixed(book: BugBook, task_id: str, commit: str | None) -> list[Bug]:
    """A fix task merged: its accepted bugs wait for QA's retest."""
    touched = []
    for bug in book.bugs:
        if bug.task == task_id and bug.status == "accepted":
            bug.status = "fixed"
            log(bug, "developer", f"fixed by {task_id}", f"commit {commit[:10] if commit else 'none'}; waiting for retest")
            touched.append(bug)
    return touched


def triage_text(book: BugBook) -> str:
    """The bugs the developer must decide on, for the Fixer's prompt."""
    lines = []
    for b in active(book):
        flags = []
        if b.reopens:
            flags.append(f"reopened {b.reopens}x")
        if b.ba_ruled:
            flags.append("the BA ruled this IS a bug: you must accept it")
        if b.qa_reviewed:
            flags.append("QA already disagreed with 'not a bug'")
        last = b.history[-1].note if b.history else ""
        lines.append(f"{b.id} ({b.criterion}) {b.title}" + (f" [{'; '.join(flags)}]" if flags else "")
                     + f"\n  expected: {b.expected}\n  actual: {b.actual}" + (f"\n  latest: {last}" if last else ""))
    return "\n".join(lines) or "none"


def retest_text(book: BugBook) -> str:
    """Bugs QA must retest, and rulings it must respect, for the QA prompt."""
    lines = [f"- {b.id} ({b.criterion}): fixed by {b.task}; before: {b.actual[:200]}. Retest it."
             for b in book.bugs if b.status == "fixed"]
    lines += [f"- {b.criterion} was ruled not a bug ({b.history[-1].note[:160] if b.history else ''}); "
              "do not report it again" for b in book.bugs if b.status == "not_a_bug"]
    return "\n".join(lines) or "none"
