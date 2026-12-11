"""Intake station (SPEC §5.1 station 1, FR-11).

Writes ``ticket.md`` (the problem statement plus the §6.1 metadata block) and
makes the factory's own clone of ``--repo`` through the VCS adapter (§13). The
source repo is never modified. Idempotent on resume: an existing valid
``ticket.md`` and clone are reused.
"""

from datetime import datetime, timezone
from pathlib import Path

from factory.runstore import RunStore, atomic_write_text
from factory.vcs.local import LocalVCS


def ticket_title(ticket_text: str, fallback: str = "ticket") -> str:
    """First non-empty line (stripped of markdown heading marks), for the run slug."""
    for line in ticket_text.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line
    return fallback


def _metadata_block(source: str, source_ref: str, now: datetime) -> str:
    return (
        "\n---\n"
        f"source: {source}\n"
        f"source_ref: {source_ref}\n"
        f"received_at: {now.isoformat()}\n"
        "---\n"
    )


def ticket_problem(ticket_text: str) -> str:
    """Remove only the final intake provenance block before model prompting."""
    body, marker, suffix = ticket_text.rpartition("\n\n---\nsource: ")
    if not marker:
        return ticket_text
    lines = suffix.splitlines()
    if (len(lines) != 4 or not lines[0] or not lines[1].startswith("source_ref: ")
            or not lines[2].startswith("received_at: ") or lines[3] != "---"):
        return ticket_text
    try:
        datetime.fromisoformat(lines[2].removeprefix("received_at: "))
    except ValueError:
        return ticket_text
    return body


def run_intake(
    store: RunStore,
    *,
    ticket_path: Path,
    repo_source: str,
    vcs: LocalVCS,
    now: datetime | None = None,
) -> Path:
    """Write ticket.md and set up the run clone; return the clone path (``repo/``)."""
    now = now or datetime.now(timezone.utc)
    ticket_file = Path(store.ticket_md)
    if not ticket_file.exists():
        problem = Path(ticket_path).read_text(encoding="utf-8").rstrip()
        meta = _metadata_block("file", str(Path(ticket_path).resolve()), now)
        atomic_write_text(ticket_file, problem + "\n" + meta)
    return vcs.setup(repo_source)
