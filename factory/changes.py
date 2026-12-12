"""Change requests sent in while a run is going (SPEC §5.3, FR-22).

The operator saves one with ``factory change <run_id> FILE``: it is written to
``runs/<id>/change_requests/CR-<n>.md``. The orchestrator absorbs the next one
whose number is above ``state.change_requests`` before its next step; the
amended ticket, the archived spec/plan (``before-CR-<n>/``) and a
``change_request`` event are the trail.
"""

import re
from pathlib import Path

from factory.runstore import RunStore, atomic_write_text

_CR_FILE = re.compile(r"^CR-(\d+)\.md$")


def _numbers(store: RunStore) -> list[int]:
    folder = Path(store.change_requests_dir)
    if not folder.is_dir():
        return []
    return sorted(int(m.group(1)) for p in folder.iterdir() if (m := _CR_FILE.match(p.name)))


def submit_change(store: RunStore, text: str) -> int:
    """Save a change request; returns its number. Empty text is refused."""
    if not text.strip():
        raise ValueError("the change request is empty")
    n = max(_numbers(store), default=0) + 1
    atomic_write_text(Path(store.change_requests_dir) / f"CR-{n}.md", text.strip() + "\n")
    return n


def next_change(store: RunStore, applied: int) -> tuple[int, str] | None:
    """The first change request not yet absorbed, as ``(n, text)``."""
    for n in _numbers(store):
        if n > applied:
            return n, (Path(store.change_requests_dir) / f"CR-{n}.md").read_text(encoding="utf-8")
    return None


def archive_dir(store: RunStore, n: int) -> Path:
    """Where the spec, plan and analyst/planner transcripts from before CR-<n> are kept."""
    return Path(store.change_requests_dir) / f"before-CR-{n}"


def ticket_section(n: int, text: str) -> str:
    return f"\n## Change request {n}\n\n{text.strip()}\n"
