"""events.jsonl writer (SPEC §6.10). Every line is redacted (§10.3) before it is written."""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory import secrets
from factory.models import Event, EventType


class EventWriter:
    """Appends one JSON object per line. Thread-safe within one process."""

    def __init__(self, path: Path, run_id: str):
        self.path = Path(path)
        self.run_id = run_id
        self._lock = threading.Lock()

    def emit(
        self,
        type: EventType,
        *,
        station: str | None = None,
        task: str | None = None,
        role: str | None = None,
        model: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_usd: float | None = None,
        duration_ms: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> Event:
        event = Event(
            ts=datetime.now(timezone.utc),
            run_id=self.run_id,
            station=station,
            task=task,
            role=role,
            type=type,
            model=model,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            detail=detail or {},
        )
        self.write(event)
        return event

    def write(self, event: Event) -> None:
        data = secrets.redact_obj(event.model_dump(mode="json", exclude_none=True))
        line = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()


def read_events(path: Path, *, tolerant: bool = False) -> list[Event]:
    """Parse every line of an events.jsonl file. ``tolerant`` skips lines that do
    not parse (a reader racing the writer can see a half-written last line)."""
    path = Path(path)
    if not path.exists():
        return []
    events: list[Event] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            events.append(Event.model_validate_json(line))
        except ValueError:
            if not tolerant:
                raise
    return events


def complete_lines(path: Path, after: int = 0) -> tuple[list[str], int]:
    """Lines ``after`` onward (0-based count of lines already seen) that end in a
    newline, and the new count. A half-written last line is left for the next read."""
    path = Path(path)
    if not path.exists():
        return [], after
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")[:-1]  # the piece after the last newline is incomplete
    return lines[after:], max(after, len(lines))
