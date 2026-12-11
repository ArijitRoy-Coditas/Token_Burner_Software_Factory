"""The bug lifecycle (SPEC §11.9): QA files, the developer triages, QA answers a
"not a bug", the BA rules, the Builder fixes, QA retests. Every step is bounded:
one QA answer and one BA ruling per bug, a reopen limit, and rulings that waive a
criterion for good, so no dispute or fix can cycle forever."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import bugs as bugbook
from factory.engines.base import AgentResult
from factory.models import (
    BAOutput,
    Bug,
    BugBook,
    FixerOutput,
    QAEvidence,
    QAReport,
    QAReviewOutput,
    QAVerdict,
    Task,
    TriageDecision,
)
from factory.stations import bug_triage
from factory.stations.agents import AgentOutcome
from factory.stations.fixer import validate_fixer_output
from factory.stations.qa import qa_row

STATEMENTS = {"AC-1": "POST /api/tasks returns 201", "AC-2": "blank title returns 400"}
REQUIRED = ["AC-1", "AC-2"]


def _ev(eid: str, ac: str, output: str) -> QAEvidence:
    return QAEvidence(id=eid, action="http_request", criterion=ac, expect="x", request=f"POST /api/tasks ({ac})",
                      output=output)


def _report(cycle: int, *verdicts: tuple[str, str], outputs: dict[str, str] | None = None) -> QAReport:
    outputs = outputs or {}
    evidence = [_ev(f"E{i}", ac, outputs.get(ac, "HTTP 201")) for i, (ac, _) in enumerate(verdicts, 1)]
    results = [QAVerdict(id=ac, verdict=v, evidence=[f"E{i}"], expected=f"{ac} as the ticket says",  # type: ignore[arg-type]
                         observed=outputs.get(ac, ""), reason="no way to check" if v == "not_testable" else "")
               for i, (ac, v) in enumerate(verdicts, 1)]
    return QAReport(cycle=cycle, results=results, evidence=evidence)


def _sync(book: BugBook, report: QAReport, max_reopens: int = 2) -> list[str]:
    return bugbook.sync_from_qa(book, report, STATEMENTS, REQUIRED, max_reopens)


# --- filing, retest, reopen -------------------------------------------------------------


def test_a_failing_criterion_is_filed_once_and_tracked_across_passes() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-1", "pass"), ("AC-2", "fail"), outputs={"AC-2": "HTTP 201"}))
    assert [(b.id, b.criterion, b.status) for b in book.bugs] == [("BUG-1", "AC-2", "open")]
    assert "HTTP 201" in book.bugs[0].actual and book.bugs[0].evidence[0].id == "E2"
    _sync(book, _report(2, ("AC-1", "pass"), ("AC-2", "fail")))
    assert len(book.bugs) == 1 and book.bugs[0].history[-1].action == "still failing"


def test_retest_passes_or_reopens_and_the_reopen_limit_closes_it() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-2", "fail")))
    bug = book.bugs[0]
    bug.status, bug.task = "accepted", "T5"
    assert bugbook.mark_fixed(book, "T5", "abc1234def") == [bug] and bug.status == "fixed"
    _sync(book, _report(2, ("AC-2", "fail")), max_reopens=1)
    assert (bug.status, bug.reopens) == ("reopened", 1)
    bug.status, bug.task = "accepted", "T6"
    bugbook.mark_fixed(book, "T6", None)
    _sync(book, _report(3, ("AC-2", "fail")), max_reopens=1)
    assert (bug.status, bug.reopens) == ("wont_fix", 2)
    assert bugbook.active(book) == []


def test_a_fixed_bug_that_passes_its_retest_is_closed() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-2", "fail")))
    book.bugs[0].status, book.bugs[0].task = "fixed", "T5"
    notes = _sync(book, _report(2, ("AC-2", "pass")))
    assert book.bugs[0].status == "retest_passed" and notes == ["BUG-1 AC-2: retest passed"]


def test_a_failed_fix_task_hands_the_bug_back_and_counts_as_a_reopen() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-2", "fail")))
    book.bugs[0].status, book.bugs[0].task = "accepted", "T5"
    bugbook.fix_failed(book, "T5", "gate never passed", max_reopens=2)
    assert (book.bugs[0].status, book.bugs[0].reopens, book.bugs[0].task) == ("open", 1, None)


def test_a_criterion_ruled_not_a_bug_is_never_filed_again_and_is_waived() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-2", "fail")))
    book.bugs[0].status = "not_a_bug"
    notes = _sync(book, _report(2, ("AC-1", "pass"), ("AC-2", "fail")))
    assert len(book.bugs) == 1 and "ruled not a bug" in notes[0]
    report = _report(2, ("AC-1", "pass"), ("AC-2", "fail"))
    assert not qa_row(report, REQUIRED).passed
    assert qa_row(report, REQUIRED, bugbook.waived(book)).passed


def test_an_unverifiable_required_criterion_is_filed() -> None:
    book = BugBook()
    _sync(book, _report(1, ("AC-1", "not_testable")))
    assert book.bugs[0].history[0].action == "filed (could not verify)"


# --- triage rules --------------------------------------------------------------------------


def _book_with(*statuses: str, ba_ruled: bool = False) -> BugBook:
    return BugBook(bugs=[Bug(id=f"BUG-{i}", criterion=f"AC-{i}", title="t", expected="e", actual="a", status=s,  # type: ignore[arg-type]
                             ba_ruled=ba_ruled) for i, s in enumerate(statuses, 1)])


def _fix(tid: str) -> Task:
    return Task(id=tid, title="fix", kind="fix", description="d", files_hint=["app.py"], depends_on=[],
                covers=["AC-1"], check="test", parallel_safe=False)


def test_every_waiting_bug_needs_one_valid_decision() -> None:
    book = _book_with("open", "reopened", "fixed")
    errors = bug_triage.validate_triage(
        [TriageDecision(bug="BUG-1", decision="accept", task="T9"),
         TriageDecision(bug="BUG-3", decision="not_a_bug", reason="r")], book, {"T5"})
    assert any("BUG-1: an accepted bug needs the id" in e for e in errors)
    assert any("BUG-3: not a bug waiting for triage" in e for e in errors)
    assert any("missing: BUG-2" in e for e in errors)
    ok = [TriageDecision(bug="BUG-1", decision="accept", task="T5"),
          TriageDecision(bug="BUG-2", decision="needs_ba", reason="ticket is silent")]
    assert bug_triage.validate_triage(ok, book, {"T5"}) == []


def test_a_bug_the_ba_ruled_real_can_only_be_accepted() -> None:
    book = _book_with("open", ba_ruled=True)
    errors = bug_triage.validate_triage([TriageDecision(bug="BUG-1", decision="not_a_bug", reason="r")], book, set())
    assert any("the BA ruled this is a bug" in e for e in errors)


def test_the_fixer_may_resolve_qa_by_triage_only_when_qa_is_the_only_failure() -> None:
    book = _book_with("open")
    out = FixerOutput(triage=[TriageDecision(bug="BUG-1", decision="not_a_bug", reason="ticket says otherwise")])
    assert validate_fixer_output(out, [], (), book, other_failures=False) == []
    assert any("write at least one fix task" in e for e in validate_fixer_output(out, [], (), book, other_failures=True))
    accepted = FixerOutput(tasks=[_fix("T1")], triage=[TriageDecision(bug="BUG-1", decision="accept", task="T1")])
    assert validate_fixer_output(accepted, [], (), book, other_failures=False) == []


# --- QA's answer and the BA's ruling (model jobs faked) ------------------------------------


def _store(tmp_path: Path):
    from factory.runstore import RunStore

    store = RunStore(tmp_path / "home", "20261212-001835-add-subtract-259f")
    store.run_dir.mkdir(parents=True)
    return store


def _fake_jobs(monkeypatch, answers: dict[str, object]) -> list[str]:
    calls: list[str] = []

    def run_role(**kw):
        calls.append(kw["role"])
        out = answers.get(kw["role"])
        if out is not None and kw.get("extra_validate") and kw["extra_validate"](out):
            out = None
        result = AgentResult(status="done", output=out, transcript_path=Path("x"), steps=1, tokens_in=1,  # type: ignore[arg-type]
                             tokens_out=1, cost_usd=0.0, duration_s=0.0, error=None)
        return AgentOutcome(result=result, output=out)  # type: ignore[arg-type]
    monkeypatch.setattr(bug_triage, "run_role", run_role)
    return calls


CONFIG = SimpleNamespace(model_for_role=lambda r: "m", qa_model=lambda: "m")
TICKET = "Add subtract. The subtract function returns a minus b."


def _apply(tmp_path, book, decision):
    return bug_triage.apply_triage(SimpleNamespace(), _store(tmp_path), CONFIG, book, [decision], ticket=TICKET,
                                   criteria=[])


def test_not_a_bug_closes_when_qa_agrees(tmp_path, monkeypatch) -> None:
    calls = _fake_jobs(monkeypatch, {"qa_review": QAReviewOutput(agree=True, reason="right, the ticket says a - b")})
    book = _book_with("open")
    res = _apply(tmp_path, book, TriageDecision(bug="BUG-1", decision="not_a_bug", reason="5 - 3 is 2"))
    assert calls == ["qa_review"] and book.bugs[0].status == "not_a_bug" and res.must_fix == []
    assert [e.who for e in book.bugs[0].history] == ["developer", "qa"]


def test_when_qa_disagrees_the_ba_rules_and_the_ruling_is_final(tmp_path, monkeypatch) -> None:
    calls = _fake_jobs(monkeypatch, {
        "qa_review": QAReviewOutput(agree=False, reason="I expected 3"),
        "ba": BAOutput(decision="bug", reason="the ticket example requires it", ticket_quote="returns a minus b"),
    })
    book = _book_with("open")
    res = _apply(tmp_path, book, TriageDecision(bug="BUG-1", decision="not_a_bug", reason="looks fine"))
    bug = book.bugs[0]
    assert calls == ["qa_review", "ba"] and (bug.status, bug.ba_ruled, bug.qa_reviewed) == ("open", True, True)
    assert res.must_fix == [bug] and "ruled a bug (final)" in bug.history[-1].action


def test_needs_ba_goes_straight_to_the_ba(tmp_path, monkeypatch) -> None:
    calls = _fake_jobs(monkeypatch, {"ba": BAOutput(decision="not_a_bug", reason="ticket is silent", ticket_quote="")})
    book = _book_with("open")
    _apply(tmp_path, book, TriageDecision(bug="BUG-1", decision="needs_ba", reason="unclear"))
    assert calls == ["ba"] and book.bugs[0].status == "not_a_bug"


@pytest.mark.parametrize("ruling", [None, BAOutput(decision="not_a_bug", reason="r", ticket_quote="words not in it")])
def test_a_missing_or_ungrounded_ruling_is_treated_as_a_bug(tmp_path, monkeypatch, ruling) -> None:
    _fake_jobs(monkeypatch, {"ba": ruling})
    book = _book_with("open")
    res = _apply(tmp_path, book, TriageDecision(bug="BUG-1", decision="needs_ba", reason="unclear"))
    assert book.bugs[0].status == "open" and book.bugs[0].ba_ruled and res.must_fix == book.bugs


# --- end to end (FakeLLM, real git, gates, a real function call) ---------------------------


def test_a_real_bug_is_accepted_fixed_and_passes_its_retest(tmp_path: Path) -> None:
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_bugs_fix", extra={"qa": {"enabled": True, "hidden_tests": "off"}})
    assert outcome == "done"
    book = bugbook.load(store)
    bug = book.bugs[0]
    assert (bug.id, bug.status, bug.task) == ("BUG-1", "retest_passed", "T2")
    assert [(e.who, e.action) for e in bug.history] == [
        ("qa", "filed"), ("developer", "accepted; fix task T2"), ("developer", "fixed by T2"), ("qa", "retest passed")]
    assert "returned 8 (int)" in bug.actual  # QA's real evidence from the wrong code
    assert "return a - b" in (store.repo_dir / "calc.py").read_text()
    assert "## Bugs" in store.summary_md.read_text()


def test_a_disputed_bug_ruled_not_a_bug_lets_the_run_finish_without_a_code_change(tmp_path: Path) -> None:
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_bugs_ba", extra={"qa": {"enabled": True, "hidden_tests": "off"}})
    assert outcome == "done"
    bug = bugbook.load(store).bugs[0]
    assert (bug.status, bug.ba_ruled, bug.qa_reviewed) == ("not_a_bug", True, True)
    assert [e.who for e in bug.history] == ["qa", "developer", "qa", "ba"]
    state = store.load_state()
    assert [t.id for t in state.tasks] == ["T1"] and state.final_gate_cycles == 1
    assert "every open bug was ruled not a bug" in store.decisions_md.read_text()
