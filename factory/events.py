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


def read_events(path: Path) -> list[Event]:
    """Parse every line of an events.jsonl file."""
    path = Path(path)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [Event.model_validate_json(line) for line in lines if line.strip()]
