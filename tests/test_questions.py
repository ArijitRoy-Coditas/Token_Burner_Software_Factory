"""Questions (SPEC §16, FR-12): events, the per-run cap, operator answers, escalation options."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.cli import app
from factory.events import EventWriter, read_events
from factory.models import Question
from factory.questions import (
    KEEP_WAITING,
    STOP_NOW,
    QuestionError,
    answer_open_question,
    ask,
    asked_count,
    escalation_question,
    open_questions,
)

from tests.report_helpers import make_store, save_state

Q = Question(question="Which colour?", options=["Blue", "Red"], default="Blue")


def _writer(store) -> EventWriter:
    return EventWriter(store.events_jsonl, store.run_id)


def test_question_and_answer_events(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    answer = ask(store, "analyst", Q, timeout_minutes=0, sleep=lambda s: None, events=_writer(store))
    assert (answer.answer, answer.by) == ("Blue", "timeout")
    events = read_events(store.events_jsonl)
    assert [e.type for e in events] == ["question", "answer"]
    assert events[0].detail["id"] == "Q1" and events[0].detail["options"] == ["Blue", "Red"]
    assert events[1].detail == {"id": "Q1", "answer": "Blue", "by": "timeout"}


def test_max_questions_uses_default_without_asking(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    for _ in range(3):
        ask(store, "analyst", Q, timeout_minutes=0, sleep=lambda s: None, max_questions=3)
    assert asked_count(store) == 3
    capped = ask(store, "analyst", Q, timeout_minutes=10, sleep=lambda s: pytest.fail("must not wait"),
                 max_questions=3, events=_writer(store))
    assert (capped.answer, capped.by) == ("Blue", "limit")
    assert asked_count(store) == 3
    assert "limit" in Path(store.decisions_md).read_text(encoding="utf-8")
    assert [e.type for e in read_events(store.events_jsonl)] == ["decision"]


def test_operator_answer_waits_in_poll(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    clock = [datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)]

    def sleep(seconds: float) -> None:
        clock[0] += timedelta(seconds=seconds)
        if open_questions(store):
            answer_open_question(store, "Q1", "  RED ")

    answer = ask(store, "analyst", Q, timeout_minutes=10, now=lambda: clock[0], sleep=sleep)
    assert (answer.answer, answer.by) == ("Red", "operator")


def test_answer_open_question_rejects_unknown_closed_and_empty(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with pytest.raises(QuestionError):
        answer_open_question(store, "Q1", "Blue")
    ask(store, "analyst", Q, timeout_minutes=0, sleep=lambda s: None)  # times out -> closed
    with pytest.raises(QuestionError, match="not an open question"):
        answer_open_question(store, "Q1", "Red")
    with pytest.raises(QuestionError, match="empty"):
        answer_open_question(store, "Q1", "  ")


def test_free_text_answer_is_kept() -> None:
    from factory.models import QuestionRecord
    from factory.questions import normalise_answer

    record = QuestionRecord(id="Q1", asked_at=datetime.now(timezone.utc), station="analyst",
                            question="q", options=["A", "B"], default="A", deadline=datetime.now(timezone.utc))
    assert normalise_answer(record, " b ") == "B"
    assert normalise_answer(record, "use C instead") == "use C instead"


def test_escalation_question_options() -> None:
    q = escalation_question()
    assert q.options == [KEEP_WAITING, STOP_NOW] and q.default == KEEP_WAITING


def test_cli_answer_refuses_unknown_question(tmp_path: Path) -> None:
    home = tmp_path / "home"
    store = make_store(home)
    save_state(store)
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(f"team: agent-grid\nhome: {home}\nproviders:\n  f: {{type: fake}}\n"
                   "models:\n  m: {provider: f, id: x, context: 1000}\ndefault: {model: m}\n", encoding="utf-8")
    bad = CliRunner().invoke(app, ["answer", store.run_id, "Q7", "Blue", "--config", str(cfg)])
    assert bad.exit_code == 1 and "not an open question" in bad.output
