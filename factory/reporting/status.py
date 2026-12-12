"""Status reporter (SPEC §14, FR-15).

``render_status`` turns ``state.json`` into the exact AC-15.1 text; every number
comes from state, never from a model. ``StatusReporter`` is the background
thread started by ``factory run``: every ``status.every_seconds`` it **reads**
state (it never writes ``state.json``; the orchestrator is the only state
writer), writes ``status.md``, appends to ``status.log`` with a ``---``
separator, prints to the console and emits a ``status_report`` event. With
``status.report_url`` set it also POSTs ``status_payload`` (JSON) there: the
organisers' central progress URL. A failed post is noted in the event only.

``human_inputs`` lists every human input from ``events.jsonl`` (operator
answers, stops, resumes, change requests) so each one is reported.
"""

import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from factory.events import EventWriter, read_events
from factory.models import RunState
from factory.runstore import RunStore, atomic_write_text, read_model_or_none

OPEN_TASK_STATUSES = ("pending", "running", "gate_failed", "in_review", "changes_requested", "approved")
LOG_SEPARATOR = "---"


def _label(phase: str) -> str:
    return phase.replace("_", " ")


def task_line(state: RunState) -> str:
    """``task: <n> of <total> · <title>`` (§14 step 2)."""
    total = len(state.tasks)
    merged = sum(t.status == "merged" for t in state.tasks)
    left = any(t.status in OPEN_TASK_STATUSES for t in state.tasks)
    n = min(merged + 1, total) if state.phase == "building" and left else total
    current = next((t for t in state.tasks if t.id == state.current_task), None)
    title = current.title if current is not None and state.phase == "building" else _label(state.phase)
    return f"task: {n} of {total} · {title}"


def render_status(state: RunState, now: datetime | None = None) -> str:
    """The AC-15.1 status block (7 lines, no trailing newline). ``now`` is shown
    in local time ``HH:MM``."""
    now = now or datetime.now()
    clock = now.astimezone().strftime("%H:%M") if now.tzinfo else now.strftime("%H:%M")
    return "\n".join([
        f"# status · team {state.team} · {clock}",
        task_line(state),
        f"station: {state.station or _label(state.phase)}",
        f"tests: {state.tests.passing} of {state.tests.total} passing",
        f"commits: {state.commits} so far",
        f"cost: ${state.cost_usd:.2f} so far",
        f"stuck on: {state.stuck_on or 'nothing'}",
    ])


def human_inputs(events_path: Path) -> list[dict[str, str]]:
    """Every human input to the run, oldest first: ``{"at", "kind", "detail"}``."""
    out: list[dict[str, str]] = []
    for e in read_events(events_path, tolerant=True):
        d = e.detail
        if e.type == "answer" and d.get("by") == "operator":
            kind, text = "answer", f"{d.get('id')}: {d.get('answer')}"
        elif e.type == "change_request":
            kind, text = "change_request", f"CR-{d.get('n')}: {str(d.get('text', ''))[:200]}"
        elif e.type == "phase_change" and d.get("reason") == "resumed":
            kind, text = "resume", f"resumed in {d.get('phase')}"
        elif e.type == "phase_change" and d.get("reason") == "STOP requested":
            kind, text = "stop", f"stopped in {d.get('phase')}"
        else:
            continue
        out.append({"at": e.ts.isoformat(), "kind": kind, "detail": text})
    return out


def status_payload(state: RunState, text: str, inputs: list[dict[str, str]], now: datetime) -> dict[str, Any]:
    """The JSON posted to ``status.report_url``. Numbers come from state only."""
    current = next((t for t in state.tasks if t.id == state.current_task), None)
    elapsed = (now.astimezone(timezone.utc) - state.started_at).total_seconds() / 60
    return {
        "team": state.team, "run_id": state.run_id, "at": now.astimezone().isoformat(),
        "stage": state.phase, "station": state.station or _label(state.phase),
        "tasks_done": sum(t.status == "merged" for t in state.tasks), "tasks_total": len(state.tasks),
        "current_task": current.title if current else None,
        "tests_passing": state.tests.passing, "tests_total": state.tests.total,
        "commits": state.commits, "cost_usd": round(state.cost_usd, 4),
        "tokens_in": state.tokens.in_, "tokens_out": state.tokens.out,
        "elapsed_minutes": round(max(0.0, elapsed), 1), "stuck_on": state.stuck_on,
        "change_requests": state.change_requests,
        "human_inputs": len(inputs), "human_input_log": inputs,
        "status_text": text,
    }


def http_post(url: str, payload: dict[str, Any]) -> None:
    httpx.post(url, json=payload, timeout=10).raise_for_status()


class StatusReporter:
    """Background status thread for one run. Reads state only."""

    def __init__(
        self, store: RunStore, every_seconds: float, *, events: EventWriter | None = None,
        echo: Callable[[str], None] = print, clock: Callable[[], datetime] = datetime.now,
        report_url: str | None = None, post: Callable[[str, dict[str, Any]], None] = http_post,
    ):
        self.store = store
        self.every_seconds = every_seconds
        self.events = events
        self.echo = echo
        self.clock = clock
        self.report_url = report_url
        self.post = post
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def report_once(self) -> str | None:
        """Write one report. Returns its text, or None when state.json is unreadable."""
        state = read_model_or_none(self.store.state_json, RunState)
        if state is None:
            return None
        now = self.clock()
        text = render_status(state, now)
        detail: dict[str, Any] = {"phase": state.phase, "text": text}
        if self.report_url:
            detail.update(self._post(state, text, now))
        with self._lock:
            atomic_write_text(self.store.status_md, text + "\n")
            log = Path(self.store.status_log)
            sep = f"{LOG_SEPARATOR}\n" if log.exists() and log.stat().st_size else ""
            with open(log, "a", encoding="utf-8") as f:
                f.write(sep + text + "\n")
            if self.events is not None:
                self.events.emit("status_report", station=state.station, detail=detail)
        self.echo(text)
        return text

    def _post(self, state: RunState, text: str, now: datetime) -> dict[str, Any]:
        """POST to the central URL; returns the outcome for the event (never the URL)."""
        try:
            self.post(self.report_url or "", status_payload(state, text, human_inputs(self.store.events_jsonl), now))
            return {"posted": True}
        except Exception as exc:  # noqa: BLE001 - a status problem never stops the run
            message = str(exc).replace(self.report_url or "", "<report_url>")  # the URL may carry a token
            return {"posted": False, "post_error": f"{type(exc).__name__}: {message[:300]}"}

    def _loop(self) -> None:
        while True:
            self._safe_report()
            if self._stop.wait(self.every_seconds):
                return

    def _safe_report(self) -> None:
        try:
            self.report_once()
        except Exception:  # noqa: BLE001 - a status problem never stops the run
            pass

    def start(self) -> None:
        """First report now, then one every ``every_seconds`` until ``stop``."""
        self._thread = threading.Thread(target=self._loop, name="factory-status", daemon=True)
        self._thread.start()

    def stop(self, final_report: bool = True) -> None:
        """Stop the thread; by default write one last report (the done/failed state)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        if final_report:
            self._safe_report()
