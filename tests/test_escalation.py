"""Escalation when every model is unavailable (SPEC §16 a): keep waiting / stop now."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from factory.events import read_events
from factory.llm.client import LLMClient, ModelUnavailable
from factory.orchestrator import MODEL_RETRY_SECONDS, Orchestrator
from factory.questions import answer_open_question, open_questions
from factory.runstore import RunStore

from tests.e2e_helpers import make_config, make_repo, make_ticket


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
        self.slept = 0.0

    def now(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)
        self.slept += seconds


def _flaky(client: LLMClient, role: str, failures: int) -> None:
    """The first ``failures`` chat calls of ``role`` fail on every model."""
    real = client.chat
    left = {"n": failures}

    def chat(*args: Any, **kwargs: Any):
        who = kwargs.get("role", args[4] if len(args) > 4 else None)
        if who == role and left["n"] > 0:
            left["n"] -= 1
            raise ModelUnavailable(["m"], ["m: HTTP 503"])
        return real(*args, **kwargs)

    client.chat = chat  # type: ignore[method-assign]


def _start(tmp_path: Path, client: LLMClient, config) -> Orchestrator:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    return Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)


def _answers(store: RunStore) -> list[dict]:
    path = Path(store.answers_jsonl)
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_keep_waiting_by_default_then_models_come_back(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    clock = Clock()
    probes = {"n": 0}
    with LLMClient(config) as client:
        _flaky(client, "builder", 1)
        orch = _start(tmp_path, client, config)
        orch.sleep, orch.now = clock.sleep, clock.now

        def back() -> bool:
            probes["n"] += 1
            return probes["n"] >= 2  # answers on the second 2-minute retry

        orch.models_back = back
        assert orch.run() == "done"
    store = orch.store
    assert _answers(store)[0]["answer"] == "keep waiting" and _answers(store)[0]["by"] == "timeout"
    state = store.load_state()
    assert state.tasks[0].status == "merged"
    assert state.tasks[0].builder_runs == 1  # the outage did not burn a builder run
    assert state.open_questions == [] and state.stuck_on is None
    assert probes["n"] == 2
    types = [e.type for e in read_events(store.events_jsonl)]
    assert "question" in types and "answer" in types
    assert "models are back" in Path(store.decisions_md).read_text(encoding="utf-8")


def test_stop_now_is_a_resumable_stop(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    clock = Clock()
    with LLMClient(config) as client:
        _flaky(client, "builder", 1)
        orch = _start(tmp_path, client, config)
        store = orch.store

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            if open_questions(store):
                answer_open_question(store, "Q1", "Stop now")

        orch.sleep, orch.now = sleep, clock.now
        orch.models_back = lambda: (_ for _ in ()).throw(AssertionError("must not wait"))
        assert orch.run() == "stopped"
        assert store.load_state().phase == "building"
        assert Path(store.report_json).is_file()

    with LLMClient(config) as client:
        resumed = Orchestrator.resume(config, client, store.run_id, skip_doctor=True)
        assert resumed.run() == "done"
    assert store.load_state().tasks[0].status == "merged"


def test_no_model_for_15_minutes_fails_with_summary(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    clock = Clock()
    with LLMClient(config) as client:
        _flaky(client, "mapper", 1)
        orch = _start(tmp_path, client, config)
        orch.sleep, orch.now = clock.sleep, clock.now
        orch.models_back = lambda: False
        assert orch.run() == "failed"
    store = orch.store
    state = store.load_state()
    assert state.phase == "failed" and "15 minutes" in (state.stuck_on or "")
    assert Path(store.summary_md).is_file()
    # 10 min question deadline (polled every 5 s) + 15 min of 2-minute retries
    assert clock.slept >= 10 * 60 + 7 * MODEL_RETRY_SECONDS


def test_question_cap_reached_still_waits(tmp_path: Path) -> None:
    config = make_config(tmp_path, limits={"max_questions": 0})
    clock = Clock()
    with LLMClient(config) as client:
        _flaky(client, "planner", 1)
        orch = _start(tmp_path, client, config)
        orch.sleep, orch.now = clock.sleep, clock.now
        orch.models_back = lambda: True
        assert orch.run() == "done"
    assert not Path(orch.store.questions_jsonl).exists()
    assert "limit" in Path(orch.store.decisions_md).read_text(encoding="utf-8")
