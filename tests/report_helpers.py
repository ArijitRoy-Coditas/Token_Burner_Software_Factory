"""Synthetic runs (state.json + events.jsonl with fixed timestamps) for the report,
status and dashboard tests."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from factory.events import EventWriter
from factory.models import Event, RunState, TaskState
from factory.runstore import RunStore, atomic_write_json

T0 = datetime(2026, 12, 12, 9, 0, 0, tzinfo=timezone.utc)
RUN_ID = "20261212-090000-pricing-a3f9"


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def make_store(home: Path, run_id: str = RUN_ID) -> RunStore:
    store = RunStore(home, run_id)
    store.ensure_layout()
    return store


def save_state(store: RunStore, **fields: Any) -> RunState:
    data: dict[str, Any] = {"run_id": store.run_id, "team": "agent-grid", "started_at": T0, "updated_at": T0}
    data.update(fields)
    state = RunState.model_validate(data)
    atomic_write_json(store.state_json, state)  # keep updated_at as given
    return state


def event(store: RunStore, seconds: float, type: str, **fields: Any) -> None:
    EventWriter(store.events_jsonl, store.run_id).write(
        Event(ts=at(seconds), run_id=store.run_id, type=type, **fields))


def phase(store: RunStore, seconds: float, to: str, frm: str = "") -> None:
    event(store, seconds, "phase_change", detail={"from": frm, "to": to})


def call(store: RunStore, seconds: float, role: str, tin: int, tout: int, cost: float = 0.0,
         task: str | None = None) -> None:
    event(store, seconds, "model_call", role=role, station=role, task=task, model="m",
          tokens_in=tin, tokens_out=tout, cost_usd=cost)


def finished_run(home: Path, run_id: str = RUN_ID) -> RunStore:
    """A done run: preflight 10 s, intake 20 s, mapping 100 s, analysing 50 s,
    planning 30 s, building 300 s; T2 took 4 builder runs."""
    store = make_store(home, run_id)
    phase(store, 10, "intake", "preflight")
    phase(store, 30, "mapping", "intake")
    call(store, 60, "mapper", 1000, 100)
    event(store, 61, "retry", role="mapper", detail={"reason": "rate_limit"})
    phase(store, 130, "analysing", "mapping")
    call(store, 150, "analyst", 2000, 200)
    phase(store, 180, "planning", "analysing")
    call(store, 190, "planner", 500, 50)
    phase(store, 210, "building", "planning")
    for i, t in enumerate((215, 250, 300, 350, 400)):
        call(store, t, "builder", 3000, 300, 0.01, task="T2" if i else "T1")
    event(store, 260, "tool_denied", role="builder", task="T2", detail={"tool": "write_file"})
    event(store, 270, "fallback", role="builder", task="T2", detail={"from": "a", "to": "b"})
    event(store, 280, "tool_call", role="builder", task="T2", detail={"tool": "read_file"})
    phase(store, 510, "done", "building")
    save_state(
        store, phase="done", station=None, commits=2, cost_usd=0.05, updated_at=at(510),
        tokens={"in": 18500, "out": 1850},
        tests={"baseline_passing": 1, "passing": 3, "total": 3},
        tasks=[TaskState(id="T1", title="Add subtract", status="merged", builder_runs=1),
               TaskState(id="T2", title="Add docs", status="merged", builder_runs=4, review_rounds=1)],
    )
    return store
