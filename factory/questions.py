"""Asking a human (SPEC §16).

``ask`` appends a question to ``questions.jsonl`` and blocks *only the calling
job* until an operator writes an answer to ``answers.jsonl`` (polled every
``poll_seconds``) or the deadline passes, when the ``default`` is recorded with
``by: timeout``. The answer is appended to ``decisions.md``. The orchestrator is
the only writer of ``state.open_questions`` — it reflects open questions by
reading the two files; this module never touches ``state.json``.

M4 ships this as the Analyst's ``blocking_question`` path and the escalation
path for "all models unavailable" (§5.3). Unattended, every question resolves to
its default at the deadline.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from factory.models import AnswerRecord, Question, QuestionRecord
from factory.runstore import RunStore

POLL_SECONDS = 5.0


@dataclass
class Answer:
    id: str
    answer: str
    by: str  # "operator" | "timeout"


def open_questions(store: RunStore) -> list[QuestionRecord]:
    """Questions in ``questions.jsonl`` with no matching line in ``answers.jsonl``."""
    asked = _read(store.questions_jsonl, QuestionRecord)
    answered = {a.id for a in _read(store.answers_jsonl, AnswerRecord)}
    return [q for q in asked if q.id not in answered]


def next_question_id(store: RunStore) -> str:
    n = len(_read(store.questions_jsonl, QuestionRecord))
    return f"Q{n + 1}"


def ask(
    store: RunStore,
    station: str,
    question: Question,
    *,
    timeout_minutes: int,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = POLL_SECONDS,
    on_asked: Callable[[str], None] | None = None,
) -> Answer:
    """Append the question, poll for an answer until the deadline, then return it
    (or the default with ``by: timeout``). Appends the outcome to ``decisions.md``."""
    now = now or (lambda: datetime.now(timezone.utc))
    qid = next_question_id(store)
    asked_at = now()
    deadline = asked_at + timedelta(minutes=timeout_minutes)
    record = QuestionRecord(
        id=qid, asked_at=asked_at, station=station, question=question.question,
        options=question.options, default=question.default, deadline=deadline,
    )
    _append(store.questions_jsonl, record)
    if on_asked is not None:
        on_asked(qid)

    answer = _poll(store, qid, deadline, now, sleep, poll_seconds)
    if answer is None:
        answer = Answer(qid, question.default, "timeout")
        _append(store.answers_jsonl, AnswerRecord(id=qid, answer=answer.answer, by="timeout", at=now()))
    _append_decision(store, station, question.question, answer)
    return answer


def _poll(
    store: RunStore, qid: str, deadline: datetime, now: Callable[[], datetime],
    sleep: Callable[[float], None], poll_seconds: float,
) -> Answer | None:
    while now() < deadline:
        for record in _read(store.answers_jsonl, AnswerRecord):
            if record.id == qid:
                return Answer(qid, record.answer, record.by)
        sleep(poll_seconds)
    # one last read, in case an answer arrived right at the deadline
    for record in _read(store.answers_jsonl, AnswerRecord):
        if record.id == qid:
            return Answer(qid, record.answer, record.by)
    return None


def record_operator_answer(store: RunStore, qid: str, answer: str,
                           now: Callable[[], datetime] | None = None) -> None:
    """CLI ``factory answer``: append an operator answer (the asking job picks it up)."""
    now = now or (lambda: datetime.now(timezone.utc))
    _append(store.answers_jsonl, AnswerRecord(id=qid, answer=answer, by="operator", at=now()))


def _append_decision(store: RunStore, station: str, question: str, answer: Answer) -> None:
    from factory.reporting.summary import append_decision

    append_decision(store, station, f"answered {question!r} with {answer.answer!r} ({answer.by})",
                    "a human was asked" if answer.by == "operator" else "the question timed out")


def _read(path: Path, model: type) -> list:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(model.model_validate_json(line))
    return out


def _append(path: Path, record) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record.model_dump(mode="json", by_alias=True), ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
