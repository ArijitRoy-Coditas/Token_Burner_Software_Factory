"""Stop between model calls, and a minutes budget that skips stopped time (SPEC §10.6, §15, §23.20)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from factory.engines.base import StopRequested
from factory.engines.native import STOPPED_NOTE
from factory.llm.client import LLMClient
from factory.models import Event, RunState
from factory.orchestrator import Orchestrator
from factory.reporting.report import worked_seconds
from factory.runstore import RunStore
from factory.stations import agents as agents_station

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.test_native_engine import builder_job, engine_for, make_client, tool, write_fixture

T0 = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)


# --- the engine stops before its next model call ------------------------------


def test_engine_stops_before_the_next_model_call(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("value = old\n")
    stop = tmp_path / "STOP"
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("edit_file", path="app.py", search="old", replace="new")]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("finish", status="done", summary="x", files_changed=["app.py"])]})
    job = builder_job(repo)
    job.stop_file = stop
    # STOP is written while the first step's tool runs (the dashboard's Stop mid-job)
    engine = engine_for(make_client(tmp_path, fixtures), after_write=lambda path: stop.write_text("stop\n"))

    with pytest.raises(StopRequested, match="after 1 step"):
        engine.run(job)

    assert (repo / "app.py").read_text() == "value = new\n"  # the finished step's work stays
    records = [json.loads(line) for line in job.transcript_path.read_text().splitlines()]
    assert sum(r["role"] == "assistant" for r in records) == 1  # the second model call never happened
    assert (records[-1]["role"], records[-1]["content"]) == ("user", STOPPED_NOTE)


def test_engine_does_not_start_when_stop_is_already_there(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    job = builder_job(repo)
    job.stop_file = tmp_path / "STOP"
    job.stop_file.write_text("stop\n")
    with pytest.raises(StopRequested, match="after 0 step"):
        engine_for(make_client(tmp_path, tmp_path / "no-fixtures")).run(job)


def test_jobs_without_a_stop_file_never_stop(tmp_path: Path) -> None:
    job = builder_job(tmp_path)
    assert job.stop_file is None and not job.stop_requested


# --- the orchestrator turns it into a graceful, resumable stop ----------------


def test_stop_during_a_builder_job_stops_the_run_and_resume_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    config = make_config(tmp_path)
    real_engine = agents_station.NativeEngine

    class StopOnFirstBuilderJob(real_engine):  # the Stop button pressed while the builder works
        stopped = False

        def run(self, job):
            if job.role == "builder" and not StopOnFirstBuilderJob.stopped:
                StopOnFirstBuilderJob.stopped = True
                Path(job.stop_file).write_text("stop\n")
            return super().run(job)

    monkeypatch.setattr(agents_station, "NativeEngine", StopOnFirstBuilderJob)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        assert orch.run() == "stopped"

    store = RunStore.open(config.home_path(), run_id)
    stopped = store.load_state()
    assert stopped.phase == "building"
    assert stopped.tasks[0].status != "failed"  # a Stop never costs the task
    events = [e for e in store.events_jsonl.read_text().splitlines() if '"STOP requested"' in e]
    assert events  # the graceful-stop event the run report uses

    with LLMClient(config) as client:
        assert Orchestrator.resume(config, client, run_id, skip_doctor=True).run() == "done"
    assert [t.status for t in store.load_state().tasks] == ["merged"]


# --- minutes budget: worked time, not time since the start --------------------


def _run_with_events(home: Path, events: list[tuple[timedelta, str, dict]]) -> RunStore:
    store = RunStore.create(home, "budget test")
    store.save_state(RunState(run_id=store.run_id, team="t", phase="building", started_at=T0, updated_at=T0))
    with open(store.events_jsonl, "w", encoding="utf-8") as f:
        for offset, kind, detail in events:
            event = Event(ts=T0 + offset, run_id=store.run_id, type=kind, station="builder", detail=detail)
            f.write(event.model_dump_json() + "\n")
    return store


def test_worked_seconds_skip_stopped_and_killed_gaps(tmp_path: Path) -> None:
    m = timedelta(minutes=1)
    store = _run_with_events(tmp_path / "home", [
        (0 * m, "phase_change", {"from": "preflight", "to": "building"}),
        (10 * m, "model_call", {}),
        (20 * m, "phase_change", {"phase": "building", "reason": "STOP requested"}),  # graceful stop
        (180 * m, "phase_change", {"phase": "building", "reason": "resumed"}),       # 2h40 later
        (190 * m, "model_call", {}),                                                  # then killed
        (400 * m, "phase_change", {"phase": "building", "reason": "resumed"}),       # 3.5h later
    ])
    # 20 min + 10 min (to the last event before the kill) + 5 min since the last resume
    assert worked_seconds(store, now=T0 + 405 * m) == pytest.approx(35 * 60)


def test_resume_preloads_worked_minutes_not_wall_clock(tmp_path: Path) -> None:
    config = make_config(tmp_path, limits={"run_max_minutes": 120})
    now = datetime.now(timezone.utc)
    store = RunStore.create(config.home_path(), "old run")
    started = now - timedelta(hours=5)  # started 5 h ago, worked 30 min of it
    store.save_state(RunState(run_id=store.run_id, team="t", phase="building", started_at=started, updated_at=started))
    with open(store.events_jsonl, "w", encoding="utf-8") as f:
        for ts, detail in ((started + timedelta(minutes=30), {"phase": "building", "reason": "STOP requested"}),
                           (now, {"phase": "building", "reason": "resumed"})):
            f.write(Event(ts=ts, run_id=store.run_id, type="phase_change", detail=detail).model_dump_json() + "\n")
    with LLMClient(config) as client:
        orch = Orchestrator(config, store, client)
        orch.budget.start(orch._worked_seconds())
    assert 29 < orch.budget.minutes < 32  # was 300 (95%+ of a 120-minute budget would have ended the run)
    assert orch.budget.warning() is None
