"""Run report (SPEC §6.14, FR-16 AC-16.5/16.6).

Computed only from ``events.jsonl`` and ``state.json``; never written by a model.

- **Timeline.** ``phase_change`` events with ``detail.to`` open a station (the
  phase); the run starts in ``preflight`` at ``state.started_at``. A STOP event
  (``detail.reason == "STOP requested"``) closes the open stretch; a resume event
  (``detail.reason == "resumed"``) closes any stretch still open at the last event
  before it (a kill leaves no event) and opens a new one. So ``duration_s`` is
  time actually worked, without stopped or killed gaps. Terminal phases
  (done/failed/stopped) are not stations.
- **Attribution.** A ``model_call`` counts toward the station open when it was
  written, and toward its ``role``.
- **Loops.** Builder runs, review rounds and cycles come from state; retries,
  fallbacks, tool denials and questions are counted events.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from factory.events import read_events
from factory.models import (
    CompareRow,
    Event,
    HeavyRole,
    LoopCounts,
    ReportTotals,
    RoleUsage,
    RunReport,
    RunState,
    SlowStation,
    StationTiming,
    TaskLoops,
    WhereItWent,
)
from factory.runstore import RunStore, atomic_write_json, is_valid_run_id, read_model_or_none

TERMINAL_PHASES = ("done", "failed", "stopped")
STOP_REASON = "STOP requested"
RESUME_REASON = "resumed"
LONG_TASK_RUNS = 2  # "any task with more than 2 builder runs"
TOP_N = 3


@dataclass
class _Station:
    timing: StationTiming
    open_since: datetime | None = None


@dataclass
class _Timeline:
    """Walks the events in order and keeps the station stretches."""

    stations: dict[str, _Station] = field(default_factory=dict)
    current: str | None = None
    last_ts: datetime | None = None

    def open(self, station: str, ts: datetime) -> None:
        self.close(ts)
        self.current = station
        if station in TERMINAL_PHASES:
            return
        entry = self.stations.get(station)
        if entry is None:
            entry = _Station(StationTiming(station=station, start=ts))
            self.stations[station] = entry
        entry.open_since = ts

    def close(self, ts: datetime | None) -> None:
        entry = self.stations.get(self.current or "")
        if entry is None or entry.open_since is None or ts is None:
            return
        entry.timing.duration_s += max(0.0, (ts - entry.open_since).total_seconds())
        entry.timing.end = ts
        entry.open_since = None

    def touch(self, ts: datetime) -> None:
        """Any event while paused (a kill before M7 left no resume event) reopens
        the current station at that event."""
        entry = self.stations.get(self.current or "")
        if entry is not None and entry.open_since is None:
            entry.open_since = ts
        self.last_ts = ts


def build_report(store: RunStore, now: datetime | None = None) -> RunReport:
    """The full report for one run. Raises FileNotFoundError without state.json."""
    now = now or datetime.now(timezone.utc)
    state = store.load_state()
    events = read_events(store.events_jsonl, tolerant=True)
    timeline = _walk(state, events)
    finished = state.phase in TERMINAL_PHASES
    ended_at = _ended_at(state, events) if finished else None
    timeline.close(ended_at or now)
    stations = [s.timing for s in timeline.stations.values()]
    if not finished:
        for s in stations:
            if s.station == timeline.current:
                s.end = None
    roles = _roles(events)
    loops = _loops(state, events)
    totals = _totals(state, events, stations, ended_at or now)
    return RunReport(
        run_id=state.run_id, team=state.team, phase=state.phase,
        started_at=state.started_at, ended_at=ended_at, generated_at=now,
        where=_where(stations, roles, loops), stations=stations, roles=roles,
        loops=loops, totals=totals,
    )


def worked_seconds(store: RunStore, now: datetime | None = None) -> float:
    """Time the run has actually been worked on (the report's ``active_s``): every
    stretch between a start or resume and the STOP or last event before the next
    resume. Time the run sat stopped or killed is not counted (§10.6, §23.20)."""
    return build_report(store, now).totals.active_s


def write_report(store: RunStore, now: datetime | None = None) -> RunReport:
    """Build the report and write ``runs/<run_id>/report.json`` atomically."""
    report = build_report(store, now)
    atomic_write_json(store.report_json, report)
    return report


# --- timeline -------------------------------------------------------------


def _walk(state: RunState, events: list[Event]) -> _Timeline:
    timeline = _Timeline()
    timeline.open("preflight", state.started_at)
    timeline.last_ts = state.started_at
    for event in events:
        if event.type == "phase_change":
            _phase_event(timeline, event)
        elif event.type != "status_report":  # the status thread is not work
            timeline.touch(event.ts)
        if event.type == "model_call":
            _attribute(timeline, event)
    return timeline


def _phase_event(timeline: _Timeline, event: Event) -> None:
    detail = event.detail
    reason = detail.get("reason")
    if reason == STOP_REASON:
        timeline.close(event.ts)
    elif reason == RESUME_REASON:
        timeline.close(timeline.last_ts)  # a kill: close at the last sign of life
        timeline.open(str(detail.get("phase") or timeline.current or "preflight"), event.ts)
    elif detail.get("to"):
        timeline.open(str(detail["to"]), event.ts)
    timeline.last_ts = event.ts


def _attribute(timeline: _Timeline, event: Event) -> None:
    entry = timeline.stations.get(timeline.current or "")
    if entry is None:
        return
    t = entry.timing
    t.model_calls += 1
    t.tokens_in += event.tokens_in or 0
    t.tokens_out += event.tokens_out or 0
    t.cost_usd += event.cost_usd or 0.0


def _ended_at(state: RunState, events: list[Event]) -> datetime:
    last = max((e.ts for e in events), default=state.updated_at)
    return max(last, state.updated_at)


# --- roles, loops, totals -------------------------------------------------

_ROLE_COUNTERS = {"retry": "retries", "fallback": "fallbacks", "tool_call": "tool_calls",
                  "tool_denied": "tool_denials"}


def _roles(events: list[Event]) -> list[RoleUsage]:
    roles: dict[str, RoleUsage] = {}
    for event in events:
        if not event.role:
            continue
        usage = roles.setdefault(event.role, RoleUsage(role=event.role))
        if event.type == "model_call":
            usage.model_calls += 1
            usage.tokens_in += event.tokens_in or 0
            usage.tokens_out += event.tokens_out or 0
            usage.cost_usd += event.cost_usd or 0.0
        counter = _ROLE_COUNTERS.get(event.type)
        if counter:
            setattr(usage, counter, getattr(usage, counter) + 1)
    return list(roles.values())


def _count(events: list[Event], type: str) -> int:
    return sum(1 for e in events if e.type == type)


def _loops(state: RunState, events: list[Event]) -> LoopCounts:
    return LoopCounts(
        tasks=[TaskLoops(id=t.id, title=t.title, status=t.status, builder_runs=t.builder_runs,
                         review_rounds=t.review_rounds) for t in state.tasks],
        final_gate_cycles=state.final_gate_cycles, ci_fix_cycles=state.ci_fix_cycles,
        retries=_count(events, "retry"), fallbacks=_count(events, "fallback"),
        tool_denials=_count(events, "tool_denied"), questions=_count(events, "question"),
    )


def _totals(state: RunState, events: list[Event], stations: list[StationTiming],
            end: datetime) -> ReportTotals:
    return ReportTotals(
        tokens_in=state.tokens.in_, tokens_out=state.tokens.out, cost_usd=state.cost_usd,
        model_calls=_count(events, "model_call"),
        wall_s=max(0.0, (end - state.started_at).total_seconds()),
        active_s=sum(s.duration_s for s in stations),
        commits=state.commits, tests_baseline=state.tests.baseline_passing,
        tests_passing=state.tests.passing, tests_total=state.tests.total,
        hidden_passing=state.hidden.passing, hidden_total=state.hidden.total,
    )


def _where(stations: list[StationTiming], roles: list[RoleUsage], loops: LoopCounts) -> WhereItWent:
    slowest = sorted(stations, key=lambda s: s.duration_s, reverse=True)[:TOP_N]
    heaviest = sorted(roles, key=lambda r: r.tokens_in + r.tokens_out, reverse=True)
    return WhereItWent(
        slowest_stations=[SlowStation(station=s.station, duration_s=s.duration_s) for s in slowest],
        heaviest_roles=[HeavyRole(role=r.role, tokens=r.tokens_in + r.tokens_out)
                        for r in heaviest if r.model_calls][:TOP_N],
        long_tasks=[t for t in loops.tasks if t.builder_runs > LONG_TASK_RUNS],
    )


# --- comparison -----------------------------------------------------------


def list_run_ids(home: Path) -> list[str]:
    """Run ids under ``<home>/runs`` that have a state.json, newest first."""
    runs = Path(home) / "runs"
    if not runs.is_dir():
        return []
    ids = [p.name for p in runs.iterdir()
           if p.is_dir() and is_valid_run_id(p.name) and (p / "state.json").is_file()]
    return sorted(ids, reverse=True)


def compare_row(report: RunReport) -> CompareRow:
    tasks = report.loops.tasks
    return CompareRow(
        run_id=report.run_id, phase=report.phase, started_at=report.started_at,
        tasks_merged=sum(t.status == "merged" for t in tasks), tasks_total=len(tasks),
        builder_runs=sum(t.builder_runs for t in tasks),
        review_rounds=sum(t.review_rounds for t in tasks),
        final_gate_cycles=report.loops.final_gate_cycles, retries=report.loops.retries,
        fallbacks=report.loops.fallbacks, tool_denials=report.loops.tool_denials,
        model_calls=report.totals.model_calls, tokens_in=report.totals.tokens_in,
        tokens_out=report.totals.tokens_out, cost_usd=report.totals.cost_usd,
        wall_s=report.totals.wall_s, commits=report.totals.commits,
        tests_passing=report.totals.tests_passing, tests_total=report.totals.tests_total,
    )


def compare_runs(home: Path, run_ids: list[str], now: datetime | None = None) -> list[CompareRow]:
    """One row per readable run, in the order given; unknown ids are skipped."""
    rows: list[CompareRow] = []
    for run_id in run_ids:
        if not is_valid_run_id(run_id):
            continue
        store = RunStore(Path(home), run_id)
        if read_model_or_none(store.state_json, RunState) is None:
            continue
        rows.append(compare_row(build_report(store, now)))
    return rows


# --- plain text -----------------------------------------------------------


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _clock(ts: datetime | None) -> str:
    return ts.astimezone().strftime("%H:%M:%S") if ts else "running"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    widths = [max(len(str(c)) for c in col) for col in zip(header, *rows)]
    def line(cells: list[str]) -> str:
        return "  " + "  ".join(str(c).ljust(w) for c, w in zip(cells, widths)).rstrip()
    return [line(header), *(line(r) for r in rows)]


def render_text(report: RunReport, compare: list[CompareRow] | None = None) -> str:
    """The plain-text report printed by ``factory report``."""
    t, loops, where = report.totals, report.loops, report.where
    started = report.started_at.astimezone().strftime("%Y-%m-%d %H:%M")
    out = [
        f"run report · {report.run_id} · team {report.team}",
        f"outcome: {report.phase} · started {started} · wall {fmt_duration(t.wall_s)}"
        f" · active {fmt_duration(t.active_s)}",
        "",
        "Where did it go",
        "  slowest stations: " + (", ".join(
            f"{s.station} {fmt_duration(s.duration_s)}" for s in where.slowest_stations) or "none"),
        "  heaviest roles: " + (", ".join(
            f"{r.role} {r.tokens:,} tok" for r in where.heaviest_roles) or "none"),
        "  tasks with >2 builder runs: " + (", ".join(
            f"{x.id} ({x.builder_runs} runs)" for x in where.long_tasks) or "none"),
        "",
        "Stations",
        *_table(["station", "start", "end", "duration", "calls", "tok in", "tok out", "cost"],
                [[s.station, _clock(s.start), _clock(s.end), fmt_duration(s.duration_s),
                  str(s.model_calls), f"{s.tokens_in:,}", f"{s.tokens_out:,}", f"${s.cost_usd:.2f}"]
                 for s in report.stations]),
        "",
        "Roles",
        *_table(["role", "calls", "tok in", "tok out", "cost", "retries", "fallbacks", "tools", "denied"],
                [[r.role, str(r.model_calls), f"{r.tokens_in:,}", f"{r.tokens_out:,}",
                  f"${r.cost_usd:.2f}", str(r.retries), str(r.fallbacks), str(r.tool_calls),
                  str(r.tool_denials)] for r in report.roles]),
        "",
        "Loops",
        *_table(["task", "status", "builder runs", "review rounds", "title"],
                [[x.id, x.status, str(x.builder_runs), str(x.review_rounds), x.title]
                 for x in loops.tasks]),
        f"  final-gate cycles {loops.final_gate_cycles} · CI cycles {loops.ci_fix_cycles}"
        f" · retries {loops.retries} · fallbacks {loops.fallbacks}"
        f" · tool denials {loops.tool_denials} · questions {loops.questions}",
        "",
        "Totals",
        f"  tokens {t.tokens_in:,} in / {t.tokens_out:,} out · cost ${t.cost_usd:.2f}"
        f" · model calls {t.model_calls} · commits {t.commits}",
        f"  tests {t.tests_baseline} at baseline → {t.tests_passing} of {t.tests_total} passing"
        f" · hidden {t.hidden_passing} of {t.hidden_total}",
    ]
    if compare:
        out += ["", "Compare", *render_compare(compare)]
    return "\n".join(out) + "\n"


def render_compare(rows: list[CompareRow]) -> list[str]:
    return _table(
        ["run", "outcome", "tasks", "builder runs", "fg cycles", "retries", "fallbacks", "denied",
         "calls", "tok in", "tok out", "cost", "wall", "tests"],
        [[r.run_id, r.phase, f"{r.tasks_merged}/{r.tasks_total}", str(r.builder_runs),
          str(r.final_gate_cycles), str(r.retries), str(r.fallbacks), str(r.tool_denials),
          str(r.model_calls), f"{r.tokens_in:,}", f"{r.tokens_out:,}", f"${r.cost_usd:.2f}",
          fmt_duration(r.wall_s), f"{r.tests_passing}/{r.tests_total}"] for r in rows],
    )
