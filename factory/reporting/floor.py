"""Factory Floor reporter (§23.49): the organisers' live screen.

A background thread, outside every agent loop: at start it sends the pipeline
(our stages), then a heartbeat every ``floor.every_seconds`` (60) and at once when
the stage or status changes, and at the end ``done`` (a finished or partial run)
or a ``blocked`` heartbeat (failed, stopped). Every value is read from the run
files (state.json, events.jsonl, answers.jsonl); the orchestrator never waits for
it. A report error is never raised: a missed heartbeat costs nothing, a crashed
factory costs the run. The team token is read through ``secrets.get`` and sent
only in the Authorization header.
"""

import json
import threading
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
CHANGE_POLL_S = 5.0
TIMEOUT_S = 5.0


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
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class FloorReporter:
    """Heartbeats for one run. ``extra_interventions`` carries people's earlier actions
    (e.g. from a previous run of the same job) so the running total stays honest."""

    def __init__(self, store: RunStore, config: FloorConfig, *, repo_url: str | None = None,
                 extra_interventions: int = 0, post: Callable[[dict[str, Any]], int | None] | None = None,
                 live: Callable[[], bool] | None = None):
        self.store = store
        self.config = config
        self.repo_url = repo_url
        self.extra = extra_interventions
        self._post = post or self._http_post
        self._live = live or (lambda: True)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last: tuple[str, str] | None = None
        self.sent_done = False

    # --- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        self.send({"type": "pipeline", "stages": STAGES, **self._stage_status()})
        self._thread = threading.Thread(target=self._loop, name="floor-reporter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT_S + 1)
        self.final()

    def final(self) -> None:
        """``done`` for a run that delivered (done/partial), else a blocked heartbeat."""
        state = _json(self.store.state_json) or {}
        if state.get("phase") in ("done", "partial"):
            if not self.sent_done:
                event = self.heartbeat()
                event.update(type="done", status="done", message=self._done_message(state))
                self.sent_done = self.send(event) in (200, 201, 202)
        else:
            self.send(self.heartbeat())

    def _loop(self) -> None:
        waited = 0.0
        while not self._stop.wait(CHANGE_POLL_S):
            waited += CHANGE_POLL_S
            now = self._stage_status()
            key = (now["stage"], now["status"])
            if key != self._last or waited >= self.config.every_seconds:
                self.send(self.heartbeat())
                waited = 0.0

    # --- message ------------------------------------------------------------

    def _stage_status(self) -> dict[str, str]:
        state = _json(self.store.state_json) or {}
        phase = state.get("phase") or "preflight"
        stage = _PHASE_STAGE.get(phase) or _PHASE_STAGE.get(self._last_phase(), "preflight")
        if phase in ("done", "partial"):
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

    def heartbeat(self) -> dict[str, Any]:
        state = _json(self.store.state_json) or {}
        stage_status = self._stage_status()
        self._last = (stage_status["stage"], stage_status["status"])
        tasks = state.get("tasks") or []
        tests = state.get("tests") or {}
        passing = int(tests.get("passing") or 0)
        total = int(tests.get("total") or 0)
        event: dict[str, Any] = {
            "type": "heartbeat", **stage_status, "now": self._now_text(state)[:200],
            "progress": {"done": sum(t.get("status") == "merged" for t in tasks), "total": len(tasks)},
            "tests": {"passed": passing, "failed": max(total - passing, 0)},
            "agents_active": 1 if stage_status["status"] == "working" else 0,
            "human_interventions": self.extra + self._interventions(),
            "usage": self._usage(),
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

    def _interventions(self) -> int:
        answers = sum(1 for a in _lines(self.store.answers_jsonl) if a.get("by") == "operator")
        resumes = sum(1 for e in _lines(self.store.events_jsonl)
                      if e.get("type") == "phase_change" and (e.get("detail") or {}).get("reason") == "resumed")
        return answers + resumes

    def _usage(self) -> dict[str, Any]:
        by: dict[str, dict[str, Any]] = {}
        calls = 0
        for e in _lines(self.store.events_jsonl):
            if e.get("type") != "model_call":
                continue
            calls += 1
            model = str((e.get("detail") or {}).get("model_id") or e.get("model") or "unknown")
            row = by.setdefault(model, {"model": model, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
            row["input_tokens"] += int(e.get("tokens_in") or 0)
            row["output_tokens"] += int(e.get("tokens_out") or 0)
            row["cost_usd"] = round(row["cost_usd"] + float(e.get("cost_usd") or 0.0), 6)
        return {"llm_calls": calls, "by_model": list(by.values())}

    def _done_message(self, state: dict[str, Any]) -> str:
        tasks = state.get("tasks") or []
        merged = sum(t.get("status") == "merged" for t in tasks)
        tests = state.get("tests") or {}
        word = "Shipped" if state.get("phase") == "done" else "Shipped partly"
        return (f"{word}: {merged}/{len(tasks)} tasks merged, "
                f"{tests.get('passing', 0)}/{tests.get('total', 0)} tests passing")[:200]

    # --- transport ------------------------------------------------------------

    def send(self, event: dict[str, Any]) -> int | None:
        try:
            return self._post(event)
        except Exception:  # noqa: BLE001 - never let reporting hurt the run
            return None

    def _http_post(self, event: dict[str, Any]) -> int | None:
        if not self.config.url or not self.config.token_env or not secrets.is_set(self.config.token_env):
            return None
        token = secrets.get(self.config.token_env)
        response = httpx.post(self.config.url, json=event, timeout=TIMEOUT_S,
                              headers={"Authorization": f"Bearer {token}"})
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
