"""Run report (SPEC §6.14, AC-16.5, AC-16.6): computed from events.jsonl + state.json."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.cli import app
from factory.models import RunReport
from factory.reporting.report import (
    build_report,
    compare_runs,
    fmt_duration,
    list_run_ids,
    render_text,
    write_report,
)

from tests.report_helpers import at, call, event, finished_run, make_store, phase, save_state


def _station(report: RunReport, name: str):
    return next(s for s in report.stations if s.station == name)


def test_timeline_durations_and_order(tmp_path: Path) -> None:
    report = build_report(finished_run(tmp_path), now=at(9999))
    assert [s.station for s in report.stations] == [
        "preflight", "intake", "mapping", "analysing", "planning", "building"]
    durations = {s.station: s.duration_s for s in report.stations}
    assert durations == {"preflight": 10, "intake": 20, "mapping": 100, "analysing": 50,
                         "planning": 30, "building": 300}
    building = _station(report, "building")
    assert building.start == at(210) and building.end == at(510)
    assert report.ended_at == at(510)
    assert report.totals.wall_s == 510 and report.totals.active_s == 510


def test_tokens_and_calls_per_station_and_role(tmp_path: Path) -> None:
    report = build_report(finished_run(tmp_path), now=at(9999))
    building = _station(report, "building")
    assert (building.model_calls, building.tokens_in, building.tokens_out) == (5, 15000, 1500)
    assert building.cost_usd == pytest.approx(0.05)
    assert _station(report, "mapping").tokens_in == 1000
    assert _station(report, "preflight").model_calls == 0
    roles = {r.role: r for r in report.roles}
    assert roles["builder"].model_calls == 5 and roles["builder"].tokens_out == 1500
    assert roles["builder"].tool_denials == 1 and roles["builder"].fallbacks == 1
    assert roles["builder"].tool_calls == 1
    assert roles["mapper"].retries == 1


def test_loops_totals_and_where_it_went(tmp_path: Path) -> None:
    report = build_report(finished_run(tmp_path), now=at(9999))
    loops = report.loops
    assert [(t.id, t.builder_runs, t.review_rounds) for t in loops.tasks] == [("T1", 1, 0), ("T2", 4, 1)]
    assert (loops.retries, loops.fallbacks, loops.tool_denials, loops.questions) == (1, 1, 1, 0)
    totals = report.totals
    assert (totals.tokens_in, totals.tokens_out, totals.commits, totals.model_calls) == (18500, 1850, 2, 8)
    assert (totals.tests_baseline, totals.tests_passing, totals.tests_total) == (1, 3, 3)
    where = report.where
    assert [s.station for s in where.slowest_stations] == ["building", "mapping", "analysing"]
    assert [r.role for r in where.heaviest_roles] == ["builder", "analyst", "mapper"]
    assert [t.id for t in where.long_tasks] == ["T2"]


def test_stop_and_kill_gaps_are_not_counted(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    phase(store, 10, "intake", "preflight")
    phase(store, 20, "mapping", "intake")
    event(store, 50, "phase_change", detail={"phase": "mapping", "reason": "STOP requested"})
    event(store, 60, "status_report", detail={})  # the status thread is not work
    event(store, 1000, "phase_change", detail={"phase": "mapping", "reason": "resumed"})
    call(store, 1010, "mapper", 10, 1)  # then killed: last sign of life at 1010
    event(store, 5000, "phase_change", detail={"phase": "mapping", "reason": "resumed"})
    phase(store, 5040, "analysing", "mapping")
    save_state(store, phase="analysing", updated_at=at(5040))
    report = build_report(store, now=at(5100))
    mapping = _station(report, "mapping")
    assert mapping.duration_s == 30 + 10 + 40
    assert mapping.model_calls == 1
    analysing = _station(report, "analysing")
    assert analysing.end is None and analysing.duration_s == 60  # still running at "now"
    assert report.ended_at is None and report.totals.wall_s == 5100


def test_failed_run_ends_at_last_event(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    phase(store, 10, "intake", "preflight")
    event(store, 25, "error", detail={"reason": "boom"})
    save_state(store, phase="failed", station="intake", updated_at=at(25))
    report = build_report(store, now=at(999))
    assert report.ended_at == at(25)
    assert _station(report, "intake").duration_s == 15 and _station(report, "intake").end == at(25)


def test_half_written_event_line_is_ignored(tmp_path: Path) -> None:
    store = finished_run(tmp_path)
    with open(store.events_jsonl, "a", encoding="utf-8") as f:
        f.write('{"ts":"2026-12-12T09:')
    assert build_report(store, now=at(9999)).totals.model_calls == 8


def test_write_report_json_and_text(tmp_path: Path) -> None:
    store = finished_run(tmp_path)
    write_report(store, now=at(9999))
    data = json.loads(Path(store.report_json).read_text(encoding="utf-8"))
    assert RunReport.model_validate(data).run_id == store.run_id
    text = render_text(RunReport.model_validate(data))
    assert text.splitlines()[0] == f"run report · {store.run_id} · team agent-grid"
    for heading in ("Where did it go", "Stations", "Roles", "Loops", "Totals"):
        assert heading in text
    assert "slowest stations: building 5m 00s, mapping 1m 40s, analysing 50s" in text
    assert "tasks with >2 builder runs: T2 (4 runs)" in text
    assert "tokens 18,500 in / 1,850 out · cost $0.05" in text


def test_compare_runs_side_by_side(tmp_path: Path) -> None:
    a = finished_run(tmp_path, "20261212-090000-pricing-a3f9")
    b = finished_run(tmp_path, "20261213-090000-pricing-b3f9")
    assert list_run_ids(tmp_path) == [b.run_id, a.run_id]
    rows = compare_runs(tmp_path, [a.run_id, b.run_id, "not-a-run", "20261214-090000-gone-0000"])
    assert [r.run_id for r in rows] == [a.run_id, b.run_id]
    assert rows[0].builder_runs == 5 and rows[0].tasks_merged == 2 and rows[0].tokens_in == 18500
    assert "builder runs" in render_text(build_report(a), rows)


def test_fmt_duration() -> None:
    assert (fmt_duration(5), fmt_duration(65), fmt_duration(3720)) == ("5s", "1m 05s", "1h 02m")


def test_cli_report_prints_and_writes_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    a = finished_run(home, "20261212-090000-pricing-a3f9")
    b = finished_run(home, "20261213-090000-pricing-b3f9")
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(
        f"team: agent-grid\nhome: {home}\nproviders:\n  p:\n    type: openai\n    base_url: http://x\n"
        "    api_key_env: FACTORY_UNSET_TEST_KEY\nmodels:\n  m:\n    provider: p\n    id: x\n    context: 1000\n"
        "default:\n  model: m\n", encoding="utf-8")
    # reading a report needs no API key
    result = CliRunner().invoke(app, ["report", a.run_id, "--compare", b.run_id, "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert "Where did it go" in result.output and "Compare" in result.output
    assert Path(a.report_json).is_file()
    missing = CliRunner().invoke(app, ["report", "20261212-090000-nothing-0000", "--config", str(cfg)])
    assert missing.exit_code == 1 and "no run" in missing.output
