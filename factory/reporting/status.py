"""Status reporter (SPEC §14, FR-15).

``render_status`` turns ``state.json`` into the exact AC-15.1 text; every number
comes from state, never from a model. ``StatusReporter`` is the background
thread started by ``factory run``: every ``status.every_seconds`` it **reads**
state (it never writes ``state.json``; the orchestrator is the only state
writer), writes ``status.md``, appends to ``status.log`` with a ``---``
separator, prints to the console and emits a ``status_report`` event.
"""

import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from factory.events import EventWriter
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


class StatusReporter:
    """Background status thread for one run. Reads state only."""

    def __init__(
        self, store: RunStore, every_seconds: float, *, events: EventWriter | None = None,
        echo: Callable[[str], None] = print, clock: Callable[[], datetime] = datetime.now,
    ):
        self.store = store
        self.every_seconds = every_seconds
        self.events = events
        self.echo = echo
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def report_once(self) -> str | None:
        """Write one report. Returns its text, or None when state.json is unreadable."""
        state = read_model_or_none(self.store.state_json, RunState)
        if state is None:
            return None
        text = render_status(state, self.clock())
        with self._lock:
            atomic_write_text(self.store.status_md, text + "\n")
            log = Path(self.store.status_log)
            sep = f"{LOG_SEPARATOR}\n" if log.exists() and log.stat().st_size else ""
            with open(log, "a", encoding="utf-8") as f:
                f.write(sep + text + "\n")
            if self.events is not None:
                self.events.emit("status_report", station=state.station,
                                 detail={"phase": state.phase, "text": text})
        self.echo(text)
        return text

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
