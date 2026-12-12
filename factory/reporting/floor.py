"""Factory Floor reporter (§23.49): the organisers' live screen.

A background thread, outside every agent loop. ``start`` returns at once: the
thread sends the pipeline (our stages) and a first heartbeat, then checks the run
files every ``floor.poll_seconds`` and sends at most one message per check:

- ``done`` as soon as the run is done or partial (the finish time), retried until
  the screen accepts it;
- ``stage_change`` when the stage or status changes (status: working,
  waiting_on_human, blocked, done);
- ``human_intervention`` when an operator answered a question;
- a heartbeat naming a task that was merged, failed or skipped;
- otherwise a heartbeat every ``floor.every_seconds`` (60).

Every message carries the full picture (stage, status, now, progress, tests,
usage), so a lost one is repaired by the next. ``stop`` ends the checks and sends
the closing message (``done`` for a delivered run, else a blocked heartbeat),
retrying for up to ``floor.final_wait_seconds``: the run's work is finished by then.

Values come from the run files (state.json, events.jsonl, answers.jsonl); the
orchestrator never waits for this thread. Sending stays under
``floor.max_per_minute`` (the server allows 30), pauses after a 429 or an error,
and never raises: a missed heartbeat costs nothing, a crashed factory costs the
run. The team token is read through ``secrets.get`` and sent only in the
Authorization header.
"""

import json
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from factory import secrets
from factory.config import FloorConfig
from factory.runstore import RunStore

STAGES = ["preflight", "map repo", "spec + questions", "plan", "build + review", "verify + QA", "ship"]
_PHASE_STAGE = {
    "preflight": "preflight", "intake": "preflight", "mapping": "map repo", "analysing": "spec + questions",
    "planning": "plan", "building": "build + review", "final_gate": "verify + QA", "shipping": "ship",
    "ci_wait": "ship", "done": "ship", "partial": "ship",
}
DELIVERED = ("done", "partial")  # these send ``done``
TASK_ENDS = ("merged", "failed", "skipped")
NOW_MAX = 200
RATE_WINDOW_S = 60.0
QUIET_AFTER_ERROR_S = 10.0  # no answer, 401, 5xx, refused: try again after this
QUIET_AFTER_429_S = 20.0
FINAL_RETRY_S = 2.0


def _json(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _lines(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _accepted(code: int | None) -> bool:
    return code is not None and 200 <= code < 300


class FloorReporter:
    """Reports one run. ``extra_interventions`` carries people's earlier actions
    (e.g. from a previous run of the same job) so the running total stays honest.
    ``post``, ``clock``, ``sleep`` and ``transport`` are for tests."""

    def __init__(self, store: RunStore, config: FloorConfig, *, repo_url: str | None = None,
                 extra_interventions: int = 0, post: Callable[[dict[str, Any]], int | None] | None = None,
                 live: Callable[[], bool] | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, transport: httpx.BaseTransport | None = None):
        self.store = store
        self.config = config
        self.repo_url = repo_url
        self.extra = extra_interventions
        self._post = post or self._http_post
        self._live = live or (lambda: True)
        self._clock = clock
        self._sleep = sleep
        self._transport = transport
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # What the screen has accepted so far (None: nothing yet).
        self._pipeline_sent = False
        self._last: tuple[str, str] | None = None  # (stage, status)
        self._last_beat: float | None = None
        self._answers: int | None = None
        self._tasks: dict[str, str] | None = None  # task id -> status
        self.sent_done = False
        # Sending limits.
        self._sent_at: deque[float] = deque()
        self._quiet_until = 0.0
        self.last_code: int | None = None

    # --- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        """Start the reporter thread and return at once: no message is sent on the caller's thread."""
        self._thread = threading.Thread(target=self._loop, name="floor-reporter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """End the checks and send the closing message (on the reporter thread when it runs).
        Waits at most ``final_wait_seconds`` plus one request."""
        self._stop.set()
        if self._thread is None:
            self._guard(self.final)
            return
        self._thread.join(timeout=self.config.final_wait_seconds + self.config.timeout_seconds + 1)

    def _loop(self) -> None:
        self._guard(self.tick)
        while not self._stop.wait(self.config.poll_seconds):
            self._guard(self.tick)
        self._guard(self.final)

    @staticmethod
    def _guard(step: Callable[[], Any]) -> None:
        try:
            step()
        except Exception:  # noqa: BLE001 - never let reporting hurt the run
            pass

    def tick(self) -> None:
        """One check: the pipeline until accepted, then at most one message."""
        if not self._pipeline_sent:
            code = self._deliver({"type": "pipeline", "stages": STAGES, **self._stage_status(self._state())})
            # A 400 will not get better by sending the same list again.
            self._pipeline_sent = _accepted(code) or code == 400
            if not self._pipeline_sent:
                return
        state = self._state()
        if state.get("phase") in DELIVERED and not self.sent_done:
            self._send_done(state)
            return
        event, mark = self._next_message(state)
        if event is not None and self._send_full(event, state):
            mark()

    def _next_message(self, state: dict[str, Any]) -> tuple[dict[str, Any] | None, Callable[[], None]]:
        """The message due now (or None) and what to remember once it is accepted."""
        answers = self._operator_answers()
        tasks = {str(t.get("id")): str(t.get("status")) for t in state.get("tasks") or []}

        def remember_all() -> None:
            self._answers, self._tasks = answers, tasks

        if self._last_beat is None:
            return self.heartbeat(state), remember_all
        stage_status = self._stage_status(state)
        if (stage_status["stage"], stage_status["status"]) != self._last:
            return {**self.heartbeat(state), "type": "stage_change"}, lambda: None
        if self._answers is not None and answers > self._answers:
            event = self.heartbeat(state)
            event.update(type="human_intervention", message="An operator answered the factory's question")

            def remember_answers() -> None:
                self._answers = answers
            return event, remember_answers
        ended = self._newly_ended(tasks)
        if ended:
            event = self.heartbeat(state)
            event["now"] = self._task_line(state, ended)

            def remember_tasks() -> None:
                self._tasks = tasks
            return event, remember_tasks
        if self._clock() - self._last_beat >= self.config.every_seconds:
            return self.heartbeat(state), lambda: None
        return None, lambda: None

    def _newly_ended(self, tasks: dict[str, str]) -> list[str]:
        before = self._tasks or {}
        return [tid for tid, status in tasks.items() if status in TASK_ENDS and before.get(tid) != status]

    @staticmethod
    def _task_line(state: dict[str, Any], ended: list[str]) -> str:
        titles = {str(t.get("id")): t for t in state.get("tasks") or []}
        parts = [f"{tid} {titles[tid].get('status')}: {titles[tid].get('title', '')}" for tid in ended]
        return "; ".join(parts)[:NOW_MAX]

    def final(self) -> None:
        """``done`` for a run that delivered (done/partial), else a blocked heartbeat;
        retried until accepted or ``final_wait_seconds`` have passed."""
        deadline = self._clock() + self.config.final_wait_seconds
        while True:
            state = self._state()
            if state.get("phase") in DELIVERED:
                if self.sent_done or self._send_done(state):
                    return
            elif self._send_full(self.heartbeat(state), state):
                return
            left = deadline - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, max(FINAL_RETRY_S, self._quiet_until - self._clock())))

    # --- message ------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        state = _json(self.store.state_json)
        return state if isinstance(state, dict) else {}

    def _stage_status(self, state: dict[str, Any] | None = None) -> dict[str, str]:
        state = self._state() if state is None else state
        phase = state.get("phase") or "preflight"
        stage = _PHASE_STAGE.get(phase) or _PHASE_STAGE.get(self._last_phase(), "preflight")
        if phase in DELIVERED:
            status = "done"
        elif phase in ("failed", "stopped") or not self._live():
            status = "blocked"
        elif state.get("open_questions"):
            status = "waiting_on_human"
        else:
            status = "working"
        return {"stage": stage, "status": status}

    def _last_phase(self) -> str:
        for event in reversed(_lines(self.store.events_jsonl)):
            if event.get("type") == "phase_change":
                to = (event.get("detail") or {}).get("from")
                if to in _PHASE_STAGE:
                    return str(to)
        return "preflight"

    def heartbeat(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        """The full picture as a heartbeat. Has no side effects."""
        state = self._state() if state is None else state
        stage_status = self._stage_status(state)
        tasks = state.get("tasks") or []
        tests = state.get("tests") or {}
        passing = int(tests.get("passing") or 0)
        total = int(tests.get("total") or 0)
        resumes, usage = self._from_events()
        event: dict[str, Any] = {
            "type": "heartbeat", **stage_status, "now": self._now_text(state)[:NOW_MAX],
            "progress": {"done": sum(t.get("status") == "merged" for t in tasks), "total": len(tasks)},
            "tests": {"passed": passing, "failed": max(total - passing, 0)},
            "agents_active": 1 if stage_status["status"] == "working" else 0,
            "human_interventions": self.extra + self._operator_answers() + resumes,
            "usage": usage,
        }
        if self.repo_url:
            event["links"] = {"repo": self.repo_url}
        return event

    def _now_text(self, state: dict[str, Any]) -> str:
        if state.get("open_questions"):
            return f"Waiting for answers to {', '.join(state['open_questions'])} (asked to avoid guessing)"
        current = next((t for t in state.get("tasks") or [] if t.get("id") == state.get("current_task")), None)
        if current:
            return f"{current['id']} {current.get('title', '')}: builder run {current.get('builder_runs', 0) + 1}"
        if state.get("stuck_on"):
            return str(state["stuck_on"])
        return {"preflight": "Checking models, tools and the database", "intake": "Cloning the repo",
                "mapping": "Reading the codebase, installing, recording the baseline",
                "analysing": "Writing the spec and acceptance criteria", "planning": "Splitting the work into tasks",
                "building": "Building and reviewing tasks", "final_gate": "Final checks and QA on the running app",
                "done": "Finished", "partial": "Finished (partly)", "failed": "Stopped on an error"}.get(
                    state.get("phase") or "", str(state.get("phase") or ""))

    def _operator_answers(self) -> int:
        return sum(1 for a in _lines(self.store.answers_jsonl) if a.get("by") == "operator")

    def _from_events(self) -> tuple[int, dict[str, Any]]:
        """One pass over events.jsonl: operator resumes, and usage per model (running totals)."""
        resumes = 0
        by: dict[str, dict[str, Any]] = {}
        calls = 0
        for e in _lines(self.store.events_jsonl):
            detail = e.get("detail") or {}
            if e.get("type") == "phase_change" and detail.get("reason") == "resumed":
                resumes += 1
            if e.get("type") != "model_call":
                continue
            calls += 1
            model = str(detail.get("model_id") or e.get("model") or "unknown")
            row = by.setdefault(model, {"model": model, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
            row["input_tokens"] += int(e.get("tokens_in") or 0)
            row["output_tokens"] += int(e.get("tokens_out") or 0)
            row["cost_usd"] = round(row["cost_usd"] + float(e.get("cost_usd") or 0.0), 6)
        return resumes, {"llm_calls": calls, "by_model": list(by.values())}

    def _done_message(self, state: dict[str, Any]) -> str:
        tasks = state.get("tasks") or []
        merged = sum(t.get("status") == "merged" for t in tasks)
        tests = state.get("tests") or {}
        word = "Shipped" if state.get("phase") == "done" else "Shipped partly"
        return (f"{word}: {merged}/{len(tasks)} tasks merged, "
                f"{tests.get('passing', 0)}/{tests.get('total', 0)} tests passing")[:NOW_MAX]

    # --- sending --------------------------------------------------------------

    def _send_done(self, state: dict[str, Any]) -> bool:
        event = self.heartbeat(state)
        event.update(type="done", status="done", message=self._done_message(state))
        self.sent_done = self._send_full(event, state)
        return self.sent_done

    def _send_full(self, event: dict[str, Any], state: dict[str, Any]) -> bool:
        """Deliver a message that carries the whole picture; remember stage/status and time on success."""
        if not _accepted(self._deliver(event)):
            return False
        self._last = (event["stage"], event["status"])
        self._last_beat = self._clock()
        return True

    def _deliver(self, event: dict[str, Any]) -> int | None:
        """Post within the limits. Returns the HTTP code, or None when not sent or no answer."""
        now = self._clock()
        if now < self._quiet_until:
            return None
        while self._sent_at and now - self._sent_at[0] >= RATE_WINDOW_S:
            self._sent_at.popleft()
        if len(self._sent_at) >= self.config.max_per_minute:
            return None
        self._sent_at.append(now)
        code = self.send(event)
        self.last_code = code
        if code == 429:
            self._quiet_until = self._clock() + QUIET_AFTER_429_S
        elif not _accepted(code):
            self._quiet_until = self._clock() + QUIET_AFTER_ERROR_S
            if code == 400:  # e.g. the server lost our stages: send them again
                self._pipeline_sent = event.get("type") == "pipeline"
        return code

    def send(self, event: dict[str, Any]) -> int | None:
        """One POST, no limits (callers outside the thread use it). Never raises."""
        try:
            return self._post(event)
        except Exception:  # noqa: BLE001 - never let reporting hurt the run
            return None

    def _http_post(self, event: dict[str, Any]) -> int | None:
        if not self.config.url or not self.config.token_env or not secrets.is_set(self.config.token_env):
            return None
        token = secrets.get(self.config.token_env)
        with httpx.Client(transport=self._transport, timeout=self.config.timeout_seconds) as client:
            response = client.post(self.config.url, json=event, headers={"Authorization": f"Bearer {token}"})
        return response.status_code


class Reporters:
    """Start and stop several reporters together (status text + Factory Floor)."""

    def __init__(self, *reporters: Any):
        self.reporters = [r for r in reporters if r is not None]

    def start(self) -> None:
        for r in self.reporters:
            r.start()

    def stop(self) -> None:
        for r in self.reporters:
            try:
                r.stop()
            except Exception:  # noqa: BLE001
                pass
