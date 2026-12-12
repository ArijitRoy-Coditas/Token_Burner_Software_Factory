"""Status reporter (SPEC §14, AC-15.1, AC-15.2): exact format, idle and done states."""

import json
from datetime import datetime
from pathlib import Path

import yaml
from typer.testing import CliRunner

from factory.cli import app
from factory.events import read_events
from factory.models import RunState, TaskState
from factory.reporting.status import StatusReporter, render_status

from tests.e2e_helpers import make_repo, make_ticket
from tests.report_helpers import T0, make_store, save_state

NOW = datetime(2026, 12, 12, 14, 35)  # naive = local time


def _state(**fields) -> RunState:
    data = {"run_id": "20261212-143005-pricing-a3f9", "team": "agent-grid", "started_at": T0, "updated_at": T0}
    data.update(fields)
    return RunState.model_validate(data)


TASKS = [
    TaskState(id="T1", title="Pricing API", status="merged", builder_runs=1),
    TaskState(id="T2", title="Pricing page", status="running", builder_runs=2),
    TaskState(id="T3", title="Docs", status="pending"),
]


def test_exact_format_mid_task() -> None:
    state = _state(phase="building", station="build", current_task="T2", tasks=TASKS, commits=1,
                   cost_usd=0.125, tests={"baseline_passing": 118, "passing": 120, "total": 126},
                   stuck_on="T2 is on its last builder run")
    assert render_status(state, NOW) == (
        "# status · team agent-grid · 14:35\n"
        "task: 2 of 3 · Pricing page\n"
        "station: build\n"
        "tests: 120 of 126 passing\n"
        "commits: 1 so far\n"
        "cost: $0.12 so far\n"
        "stuck on: T2 is on its last builder run"
    )


def test_idle_before_plan() -> None:
    state = _state(phase="mapping", station="mapper")
    assert render_status(state, NOW).splitlines()[1:] == [
        "task: 0 of 0 · mapping", "station: mapper", "tests: 0 of 0 passing",
        "commits: 0 so far", "cost: $0.00 so far", "stuck on: nothing",
    ]


def test_idle_between_tasks_shows_phase_name() -> None:
    tasks = [TASKS[0], TASKS[1].model_copy(update={"status": "merged"}), TASKS[2]]
    state = _state(phase="building", station="build", current_task=None, tasks=tasks, commits=2)
    assert render_status(state, NOW).splitlines()[1] == "task: 3 of 3 · building"


def test_final_gate_state_is_total_of_total() -> None:
    tasks = [t.model_copy(update={"status": "merged"}) for t in TASKS]
    state = _state(phase="final_gate", station=None, tasks=tasks, commits=3)
    lines = render_status(state, NOW).splitlines()
    assert lines[1] == "task: 3 of 3 · final gate"
    assert lines[2] == "station: final gate"


def test_done_state() -> None:
    tasks = [TASKS[0], TASKS[1].model_copy(update={"status": "failed"}),
             TASKS[2].model_copy(update={"status": "skipped"})]
    state = _state(phase="done", station=None, tasks=tasks, commits=1, cost_usd=1.005,
                   tests={"baseline_passing": 1, "passing": 2, "total": 2})
    assert render_status(state, NOW) == (
        "# status · team agent-grid · 14:35\n"
        "task: 3 of 3 · done\n"
        "station: done\n"
        "tests: 2 of 2 passing\n"
        "commits: 1 so far\n"
        "cost: $1.00 so far\n"
        "stuck on: nothing"
    )


def test_failed_keeps_reason() -> None:
    state = _state(phase="failed", station="analyst", stuck_on="analyst failed: invalid output")
    lines = render_status(state, NOW).splitlines()
    assert lines[1] == "task: 0 of 0 · failed"
    assert lines[-1] == "stuck on: analyst failed: invalid output"


def test_reporter_writes_md_log_event_and_console(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    save_state(store, phase="building", station="build", current_task="T2", tasks=TASKS)
    from factory.events import EventWriter

    printed: list[str] = []
    reporter = StatusReporter(store, 180, events=EventWriter(store.events_jsonl, store.run_id),
                              echo=printed.append, clock=lambda: NOW)
    state_before = Path(store.state_json).read_bytes()
    first = reporter.report_once()
    second = reporter.report_once()
    assert first == second and printed == [first, second]
    assert Path(store.status_md).read_text(encoding="utf-8") == first + "\n"
    assert Path(store.status_log).read_text(encoding="utf-8") == f"{first}\n---\n{first}\n"
    events = [e for e in read_events(store.events_jsonl) if e.type == "status_report"]
    assert len(events) == 2 and events[0].detail["text"] == first
    assert Path(store.state_json).read_bytes() == state_before  # read only


def test_reporter_thread_reports_now_and_on_stop(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    save_state(store, phase="planning", station="planner")
    printed: list[str] = []
    reporter = StatusReporter(store, 3600, echo=printed.append, clock=lambda: NOW)
    reporter.start()
    reporter.stop()
    assert len(printed) == 2  # one at start, one final
    assert Path(store.status_log).read_text(encoding="utf-8").count("---") == 1


def test_reporter_without_state_does_nothing(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    assert StatusReporter(store, 1, echo=lambda _: None).report_once() is None
    assert not Path(store.status_md).exists()


# --- through the CLI -----------------------------------------------------------


def _fake_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(yaml.safe_dump({
        "team": "agent-grid", "home": str(tmp_path / "home"),
        "providers": {"fake": {"type": "fake", "scenario": "e2e"}},
        "models": {"m": {"provider": "fake", "id": "fake/m", "context": 16000}},
        "default": {"model": "m"},
    }), encoding="utf-8")
    return cfg


def test_cli_run_reports_status_and_writes_run_id_and_report(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    cfg = _fake_config(tmp_path)
    id_file = tmp_path / "launch" / "run_id"
    result = CliRunner().invoke(app, ["run", "--ticket", str(ticket), "--repo", str(source), "--config", str(cfg),
                                      "--no-dashboard", "--skip-doctor", "--run-id-file", str(id_file)])
    assert result.exit_code == 0, result.output
    run_id = id_file.read_text(encoding="utf-8").strip()
    run_dir = tmp_path / "home" / "runs" / run_id
    status = (run_dir / "status.md").read_text(encoding="utf-8").splitlines()
    assert status[1:] == ["task: 1 of 1 · done", "station: done", "tests: 1 of 1 passing",
                          "commits: 1 so far", "cost: $0.00 so far", "stuck on: nothing"]
    assert "# status · team agent-grid" in result.output
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert report["phase"] == "done"
    assert report["totals"]["tokens_in"] == state["tokens"]["in"]
    assert sum(s["tokens_in"] for s in report["stations"]) == state["tokens"]["in"]
    assert sum(r["tokens_in"] for r in report["roles"]) == state["tokens"]["in"]

    printed = CliRunner().invoke(app, ["status", run_id, "--config", str(cfg)])
    assert printed.exit_code == 0 and "task: 1 of 1 · done" in printed.output


# --- central progress URL and human inputs (SPEC §14, AC-15.3, AC-12.5) --------


def test_report_posts_payload_to_central_url(tmp_path: Path) -> None:
    from factory.events import EventWriter
    from tests.report_helpers import event

    store = make_store(tmp_path)
    save_state(store, phase="building", station="build", current_task="T2", tasks=TASKS, commits=1,
               cost_usd=0.125, tests={"baseline_passing": 3, "passing": 4, "total": 5}, change_requests=1)
    event(store, 10, "answer", detail={"id": "Q1", "answer": "B", "by": "operator"})
    event(store, 11, "answer", detail={"id": "Q2", "answer": "A", "by": "timeout"})  # not a human input
    event(store, 12, "change_request", detail={"n": 1, "text": "Also add multiply"})
    event(store, 13, "phase_change", detail={"phase": "building", "reason": "resumed"})
    posts: list[tuple[str, dict]] = []
    reporter = StatusReporter(store, 180, events=EventWriter(store.events_jsonl, store.run_id),
                              echo=lambda _: None, clock=lambda: NOW,
                              report_url="https://central.example/report", post=lambda u, p: posts.append((u, p)))
    text = reporter.report_once()

    [(url, payload)] = posts
    assert url == "https://central.example/report"
    assert payload["team"] == "agent-grid" and payload["stage"] == "building"
    assert (payload["tasks_done"], payload["tasks_total"], payload["current_task"]) == (1, 3, "Pricing page")
    assert (payload["tests_passing"], payload["tests_total"], payload["commits"]) == (4, 5, 1)
    assert payload["cost_usd"] == 0.125 and payload["status_text"] == text
    assert payload["human_inputs"] == 3
    assert [i["kind"] for i in payload["human_input_log"]] == ["answer", "change_request", "resume"]
    json.dumps(payload)  # serialisable
    [ev] = [e for e in read_events(store.events_jsonl) if e.type == "status_report"]
    assert ev.detail["posted"] is True


def test_failed_post_never_stops_the_report_and_hides_the_url(tmp_path: Path) -> None:
    from factory.events import EventWriter

    store = make_store(tmp_path)
    save_state(store, phase="mapping", station="mapper")
    url = "https://central.example/report?key=sekret"

    def boom(u: str, _p: dict) -> None:
        raise RuntimeError(f"502 for url {u}")

    reporter = StatusReporter(store, 180, events=EventWriter(store.events_jsonl, store.run_id),
                              echo=lambda _: None, clock=lambda: NOW, report_url=url, post=boom)
    assert reporter.report_once() is not None
    assert Path(store.status_md).exists()
    [ev] = [e for e in read_events(store.events_jsonl) if e.type == "status_report"]
    assert ev.detail["posted"] is False and "sekret" not in ev.detail["post_error"]


def test_no_url_means_no_post(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    save_state(store, phase="mapping", station="mapper")
    posts: list = []
    StatusReporter(store, 180, echo=lambda _: None, clock=lambda: NOW,
                   post=lambda u, p: posts.append(u)).report_once()
    assert posts == []
