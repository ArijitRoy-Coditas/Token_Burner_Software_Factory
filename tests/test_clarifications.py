"""The Analyst asks instead of assuming (SPEC §16, §23.45).

Scenario ``e2e_questions``: the Analyst asks two questions. They are posted
together, answered in any order, and the answers reach the spec: a non-default
answer has the Analyst rewrite it, and spec.md always ends with a Clarifications
section that every later agent reads. No network, no model API.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from factory.llm.client import LLMClient
from factory.models import AnalystOutput, Clarifications, check_spec_headings
from factory.orchestrator import Orchestrator
from factory.questions import open_questions, answer_open_question
from factory.runstore import RunStore, read_model_or_none
from factory.tools.registry import finish_schema

from tests.e2e_helpers import make_config, make_repo, make_ticket

T0 = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)


def _start(tmp_path: Path, limits: dict[str, int] | None = None):
    source = tmp_path / "source"
    make_repo(source)
    config = make_config(tmp_path, "e2e_questions", limits)
    return config, source, make_ticket(tmp_path / "ticket.md")


def _drive(orch: Orchestrator, on_sleep) -> None:  # noqa: ANN001
    """A fake clock: each poll moves it on; ``on_sleep`` plays the operator."""
    clock = [T0]
    orch.now = lambda: clock[0]

    def sleep(seconds: float) -> None:
        clock[0] += timedelta(seconds=seconds)
        on_sleep(orch.store)

    orch.sleep = sleep


def _answer_first_with(option: str):
    def on_sleep(store: RunStore) -> None:
        if any(q.id == "Q1" for q in open_questions(store)):
            answer_open_question(store, "Q1", option)
    return on_sleep


def _transcripts(store: RunStore, ident: str) -> list[Path]:
    return sorted(Path(store.transcripts_dir).glob(f"analyst-{ident}-*.jsonl"))


def test_a_different_answer_rewrites_the_spec(tmp_path: Path) -> None:
    config, source, ticket = _start(tmp_path)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        _drive(orch, _answer_first_with("INTEGERS ONLY"))
        assert orch.run() == "done"
    store = RunStore.open(config.home_path(), orch.store.run_id)

    data = read_model_or_none(store.clarifications_json, Clarifications)
    assert data is not None and data.applied and data.reanalysed
    assert [(i.id, i.answer, i.by) for i in data.items] == [
        ("Q1", "integers only", "operator"), ("Q2", "raise TypeError", "timeout")]

    spec = Path(store.spec_md).read_text(encoding="utf-8")
    assert "Inputs are integers only (answered by a person)." in spec  # the rewrite
    assert spec.count("## Clarifications") == 1 and "**integers only** (answered by a person)" in spec
    assert check_spec_headings(spec) == []
    # Both questions were posted together, and the rewrite asked nothing new.
    lines = Path(store.questions_jsonl).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["Q1", "Q2"]
    rewrite = _transcripts(store, "analyst-clarified")
    assert rewrite and "integers only" in rewrite[0].read_text(encoding="utf-8")
    assert "rewrote the spec to follow the answers to Q1" in Path(store.decisions_md).read_text(encoding="utf-8")
    state = store.load_state()
    assert state.open_questions == [] and state.phase == "done"


def test_defaults_keep_the_spec_without_a_second_analyst_run(tmp_path: Path) -> None:
    config, source, ticket = _start(tmp_path)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        _drive(orch, lambda store: None)  # nobody answers
        assert orch.run() == "done"
    store = RunStore.open(config.home_path(), orch.store.run_id)
    data = read_model_or_none(store.clarifications_json, Clarifications)
    assert data is not None and data.applied and not data.reanalysed
    assert {i.by for i in data.items} == {"timeout"}
    assert _transcripts(store, "analyst-clarified") == []
    spec = Path(store.spec_md).read_text(encoding="utf-8")
    assert "Inputs are numbers, matching the existing add function." in spec
    assert "nobody answered in time" in spec


def test_question_limit_uses_the_default_without_asking(tmp_path: Path) -> None:
    config, source, ticket = _start(tmp_path, limits={"max_questions": 1})
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        _drive(orch, _answer_first_with("any numbers"))
        assert orch.run() == "done"
    store = RunStore.open(config.home_path(), orch.store.run_id)
    data = read_model_or_none(store.clarifications_json, Clarifications)
    assert [(i.id, i.by) for i in data.items] == [("Q1", "operator"), (None, "limit")]
    assert len(Path(store.questions_jsonl).read_text(encoding="utf-8").splitlines()) == 1
    assert "not asked (question limit reached)" in Path(store.spec_md).read_text(encoding="utf-8")


def test_kill_while_waiting_then_resume_never_asks_twice(tmp_path: Path) -> None:
    config, source, ticket = _start(tmp_path)

    def killed(store: RunStore) -> None:
        raise KeyboardInterrupt("simulated kill while waiting for answers")

    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        _drive(orch, killed)
        with pytest.raises(KeyboardInterrupt):
            orch.run()
        run_id = orch.store.run_id
    store = RunStore.open(config.home_path(), run_id)
    assert [q.id for q in open_questions(store)] == ["Q1", "Q2"]
    answer_open_question(store, "Q2", "treat it as 0")  # answered while no process ran

    with LLMClient(config) as client:
        orch2 = Orchestrator.resume(config, client, run_id, skip_doctor=True)
        _drive(orch2, _answer_first_with("any numbers"))
        assert orch2.run() == "done"
    data = read_model_or_none(store.clarifications_json, Clarifications)
    assert [(i.id, i.answer, i.by) for i in data.items] == [
        ("Q1", "any numbers", "operator"), ("Q2", "treat it as 0", "operator")]
    assert data.reanalysed  # Q2's answer is not the default
    assert len(Path(store.questions_jsonl).read_text(encoding="utf-8").splitlines()) == 2


def test_questions_field_shapes_and_the_hidden_legacy_field() -> None:
    spec = ("# Spec: x\n## Goal\n## Users and scenarios\n## Functional behaviour\n## API / data changes\n"
            "## UI changes\n## Rules that apply\n## Out of scope\n## Assumptions\n")
    ac = [{"id": "AC-1", "statement": "s", "type": "logic", "source_quote": "q q", "how_to_verify": "v"}]
    one = {"question": "Which?", "options": ["A", "B"], "default": "A"}
    for value, expected in ((None, 0), ("null", 0), ([], 0), (one, 1), ([one], 1), (json.dumps([one]), 1)):
        assert len(AnalystOutput.model_validate({"spec_md": spec, "acceptance": ac, "questions": value})
                   .questions) == expected
    folded = AnalystOutput.model_validate({"spec_md": spec, "acceptance": ac, "questions": [one],
                                           "blocking_question": {**one, "question": " Which? "}})
    assert len(folded.questions) == 1  # same question once
    legacy = AnalystOutput.model_validate({"spec_md": spec, "acceptance": ac, "blocking_question": one})
    assert [q.question for q in legacy.questions] == ["Which?"]
    params = finish_schema(AnalystOutput, structured=True)["function"]["parameters"]
    assert "questions" in params["properties"] and "blocking_question" not in params["properties"]
    dropped = AnalystOutput.model_validate({"spec_md": spec, "acceptance": ac,
                                            "questions": [{**one, "default": "C"}]})
    assert dropped.questions == []  # an unaskable question is dropped, the output stands


def test_terminal_notice_names_every_question_and_how_to_answer(tmp_path: Path) -> None:
    import io

    from factory.models import Question
    from factory.questions import announce_questions, post_question
    from tests.report_helpers import make_store

    store = make_store(tmp_path)
    records = [post_question(store, "analyst", Question(question=f"Pick {n}?", options=["A", "B"], default="A"),
                             timeout_minutes=10, now=lambda: T0) for n in (1, 2)]
    out = io.StringIO()
    announce_questions(store.run_id, records, stream=out)
    text = out.getvalue()
    assert "2 question(s)" in text and "Q1: Pick 1?" in text and "Q2: Pick 2?" in text
    assert f'factory answer {store.run_id} Q1 "' in text and "(default: A)" in text


def test_a_malformed_question_never_fails_the_analyst() -> None:
    spec = ("# Spec: x\n## Goal\n## Users and scenarios\n## Functional behaviour\n## API / data changes\n"
            "## UI changes\n## Rules that apply\n## Out of scope\n## Assumptions\n")
    ac = [{"id": "AC-1", "statement": "s", "type": "logic", "source_quote": "q q", "how_to_verify": "v"}]
    out = AnalystOutput.model_validate({"spec_md": spec, "acceptance": ac, "questions": [
        {"question": "Case?", "options": ["Yes", "No"], "default": "yes"},          # default in another case
        {"question": "Many?", "options": ["a", "b", "c", "d"], "default": "d"},     # 4 options: keep the default
        {"question": "No default?", "options": ["x", "y"]},                         # first option recommended
        {"question": "Bad default?", "options": ["x", "y"], "default": "z"},        # dropped
        {"question": "One option?", "options": ["only"], "default": "only"},        # dropped
        "Just a sentence?",                                                         # dropped
    ]})
    assert [(q.question, q.options, q.default) for q in out.questions] == [
        ("Case?", ["Yes", "No"], "Yes"), ("Many?", ["d", "a", "b"], "d"), ("No default?", ["x", "y"], "x")]
