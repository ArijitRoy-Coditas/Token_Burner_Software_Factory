"""Asking a human (SPEC §16).

``ask`` appends a question to ``questions.jsonl`` and blocks *only the calling
job* until an operator writes an answer to ``answers.jsonl`` (polled every
``poll_seconds``) or the deadline passes, when the ``default`` is recorded with
``by: timeout``. The answer is appended to ``decisions.md``. The orchestrator is
the only writer of ``state.open_questions`` — it reflects open questions by
reading the two files; this module never touches ``state.json``.

Used for the Analyst's questions (posted together with ``post_question`` and
answered in any order through ``wait_for_answers``, §23.45) and the
orchestrator's escalation when every model is unavailable (§16 a:
``escalation_question``). At most
``limits.max_questions`` are asked per run (AC-12.1); past that the default is
used without asking. Each question and answer is also an event. Unattended,
every question resolves to its default at the deadline.
"""

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from factory.events import EventWriter
from factory.models import AnswerRecord, Question, QuestionRecord
from factory.runstore import RunStore

POLL_SECONDS = 5.0
KEEP_WAITING = "keep waiting"
STOP_NOW = "stop now"


@dataclass
class Answer:
    id: str
    answer: str
    by: str  # "operator" | "timeout" | "limit" (question cap reached; never asked)


def escalation_question() -> Question:
    """§16 (a): every fallback model failed."""
    return Question(
        question=("All models are unavailable (every fallback failed). Keep waiting "
                  "(retry every 2 minutes for up to 15 minutes) or stop now (resumable later)?"),
        options=[KEEP_WAITING, STOP_NOW], default=KEEP_WAITING,
    )


def asked_count(store: RunStore) -> int:
    return len(_read(store.questions_jsonl, QuestionRecord))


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
    events: EventWriter | None = None,
    max_questions: int | None = None,
) -> Answer:
    """Append the question, poll for an answer until the deadline, then return it
    (or the default with ``by: timeout``). Appends the outcome to ``decisions.md``.
    Over ``max_questions`` the default is returned at once with ``by: limit``."""
    now = now or (lambda: datetime.now(timezone.utc))
    record = post_question(store, station, question, timeout_minutes=timeout_minutes, now=now,
                           events=events, max_questions=max_questions)
    if record is None:
        return Answer("", question.default, "limit")
    if on_asked is not None:
        on_asked(record.id)
    return wait_for_answers(store, [record], now=now, sleep=sleep, poll_seconds=poll_seconds,
                            events=events)[record.id]


def post_question(
    store: RunStore,
    station: str,
    question: Question,
    *,
    timeout_minutes: int,
    now: Callable[[], datetime] | None = None,
    events: EventWriter | None = None,
    max_questions: int | None = None,
) -> QuestionRecord | None:
    """Append one question to ``questions.jsonl`` (and a ``question`` event) without
    waiting. Over ``max_questions`` nothing is posted: the default is logged as a
    ``limit`` decision and None is returned."""
    now = now or (lambda: datetime.now(timezone.utc))
    if max_questions is not None and asked_count(store) >= max_questions:
        from factory.reporting.summary import append_decision

        append_decision(store, station, f"used the default {question.default!r} for {question.question!r}",
                        f"the run already asked its {max_questions} questions (limit)")
        if events is not None:
            events.emit("decision", station=station, detail={
                "question": question.question, "answer": question.default, "by": "limit"})
        return None
    asked_at = now()
    record = QuestionRecord(
        id=next_question_id(store), asked_at=asked_at, station=station, question=question.question,
        options=question.options, default=question.default,
        deadline=asked_at + timedelta(minutes=timeout_minutes),
    )
    _append(store.questions_jsonl, record)
    if events is not None:
        events.emit("question", station=station, detail={
            "id": record.id, "question": record.question, "options": record.options,
            "default": record.default, "deadline": record.deadline.isoformat()})
    return record


def find_question(store: RunStore, qid: str) -> QuestionRecord | None:
    return next((q for q in _read(store.questions_jsonl, QuestionRecord) if q.id == qid), None)


def wait_for_answers(
    store: RunStore,
    records: list[QuestionRecord],
    *,
    now: Callable[[], datetime] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = POLL_SECONDS,
    events: EventWriter | None = None,
) -> dict[str, Answer]:
    """Poll ``answers.jsonl`` until every question is answered or past its own
    deadline (then its default is recorded with ``by: timeout``). Questions asked
    together are answered in any order; each outcome is an ``answer`` event and a
    ``decisions.md`` line. Returns answers by question id."""
    now = now or (lambda: datetime.now(timezone.utc))
    waiting = {r.id: r for r in records}
    answers: dict[str, Answer] = {}
    while True:
        found = _answers_by_id(store)
        for qid in list(waiting):
            record = waiting[qid]
            if qid in found:
                answers[qid] = found[qid]
            elif now() >= record.deadline:
                answers[qid] = Answer(qid, record.default, "timeout")
                _append(store.answers_jsonl, AnswerRecord(id=qid, answer=record.default, by="timeout", at=now()))
            else:
                continue
            del waiting[qid]
            if events is not None:
                events.emit("answer", station=record.station,
                            detail={"id": qid, "answer": answers[qid].answer, "by": answers[qid].by})
            _append_decision(store, record.station, record.question, answers[qid])
        if not waiting:
            return answers
        sleep(poll_seconds)


def _answers_by_id(store: RunStore) -> dict[str, Answer]:
    out: dict[str, Answer] = {}
    for record in _read(store.answers_jsonl, AnswerRecord):
        out.setdefault(record.id, Answer(record.id, record.answer, record.by))
    return out


def announce_questions(run_id: str, records: list[QuestionRecord], stream=None) -> None:  # noqa: ANN001
    """Tell the person at the terminal that the run is waiting for them (with a bell).
    The dashboard shows the same questions as cards."""
    out = stream if stream is not None else sys.stderr
    if not records:
        return
    until = min(r.deadline for r in records).astimezone().strftime("%H:%M")
    lines = [f"\a\n=== The factory has {len(records)} question(s) for you (run {run_id}). "
             f"Unanswered by {until}, the default is used. ==="]
    for r in records:
        lines.append(f"{r.id}: {r.question}")
        lines.append(f"    options: {' | '.join(r.options)}   (default: {r.default})")
    lines.append(f"Answer on the dashboard, or: factory answer {run_id} {records[0].id} \"<option or your own words>\"")
    try:
        print("\n".join(lines) + "\n", file=out, flush=True)
    except (OSError, ValueError):  # no terminal (closed stream): the dashboard still shows them
        pass


class QuestionError(ValueError):
    """An operator answer that cannot be recorded (unknown or closed question, empty text)."""


def normalise_answer(question: QuestionRecord, text: str) -> str:
    """The matching option (case-insensitive) if the text names one, else the text."""
    text = text.strip()
    for option in question.options:
        if option.lower() == text.lower():
            return option
    return text


def answer_open_question(store: RunStore, qid: str, text: str,
                         now: Callable[[], datetime] | None = None) -> str:
    """CLI ``factory answer`` and the dashboard: record an operator answer to an
    *open* question. Returns the answer as recorded."""
    if not text.strip():
        raise QuestionError("the answer is empty")
    question = next((q for q in open_questions(store) if q.id == qid), None)
    if question is None:
        raise QuestionError(f"{qid} is not an open question of run {store.run_id}")
    answer = normalise_answer(question, text)
    record_operator_answer(store, qid, answer, now)
    return answer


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
