"""Run directory layout (SPEC §4), run_id format and atomic writes (§6.9)."""

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, TypeVar

from pydantic import BaseModel, ValidationError

from factory.models import RUN_ID_PATTERN, RunState

if os.name == "nt":
    import msvcrt
else:
    import fcntl

M = TypeVar("M", bound=BaseModel)

SLUG_MAX_CHARS = 12
_RUN_ID_RE = re.compile(RUN_ID_PATTERN)
_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_CREATE_ATTEMPTS = 20


# --- run_id ---------------------------------------------------------------


def slugify(title: str, max_chars: int = SLUG_MAX_CHARS) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:max_chars].strip("-") or "run"


def make_run_id(title: str, now: datetime | None = None) -> str:
    """``YYYYMMDD-HHMMSS-<slug, max 12 chars>-<4 random hex>`` (local time)."""
    now = now or datetime.now()
    return f"{now:%Y%m%d-%H%M%S}-{slugify(title)}-{os.urandom(2).hex()}"


def is_valid_run_id(run_id: str) -> bool:
    return bool(_RUN_ID_RE.match(run_id))


def _safe_part(value: str, what: str) -> str:
    """Reject path components that could escape the run directory."""
    if not _SAFE_PART_RE.match(value) or ".." in value:
        raise ValueError(f"unsafe {what}: {value!r}")
    return value


# --- atomic writes --------------------------------------------------------


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_text(path: Path, text: str) -> None:
    """Write to a temp file in the same directory, fsync, then rename over ``path``.
    Readers see the old content or the new content, never a partial file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def to_jsonable(data: BaseModel | Any) -> Any:
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json", by_alias=True)
    return data


def atomic_write_json(path: Path, data: BaseModel | Any) -> None:
    text = json.dumps(to_jsonable(data), indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, text)


def read_model(path: Path, model: type[M]) -> M:
    return model.model_validate_json(Path(path).read_text(encoding="utf-8"))


def read_model_or_none(path: Path, model: type[M]) -> M | None:
    """The parsed file, or None if it is missing or does not validate (§5.3 resume)."""
    try:
        return read_model(path, model)
    except (OSError, ValidationError):
        return None


# --- run store ------------------------------------------------------------


def _run_file(name: str) -> property:
    def fget(self: "RunStore") -> Path:
        return self.run_dir / name

    return property(fget)


@dataclass(frozen=True)
class RunStore:
    """Paths of one run (SPEC §4). ``home`` is the resolved factory_home."""

    home: Path
    run_id: str

    def __post_init__(self) -> None:
        if not is_valid_run_id(self.run_id):
            raise ValueError(f"invalid run_id: {self.run_id!r}")

    @classmethod
    def create(cls, home: Path, title: str, now: datetime | None = None) -> "RunStore":
        """Reserve a new, unique run id by creating its run directory exclusively."""
        runs = Path(home) / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        for _ in range(_CREATE_ATTEMPTS):
            store = cls(Path(home), make_run_id(title, now))
            if store.workspace_dir.exists():
                continue
            try:
                store.run_dir.mkdir()
            except FileExistsError:
                continue
            store.ensure_layout()
            return store
        raise RuntimeError("could not allocate a unique run_id")

    @classmethod
    def open(cls, home: Path, run_id: str) -> "RunStore":
        store = cls(Path(home), run_id)
        if not store.run_dir.is_dir():
            raise FileNotFoundError(f"no run {run_id} under {home}")
        return store

    def ensure_layout(self) -> None:
        for d in (
            self.run_dir, self.workspace_dir, self.hidden_files_dir,
            self.tasks_dir, self.transcripts_dir, self.screenshots_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    # factory_home level
    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def sandbox_home(self) -> Path:
        return self.home / "sandbox_home"

    @property
    def sources_dir(self) -> Path:
        return self.home / "sources"

    # workspace/<run_id>/
    @property
    def workspace_dir(self) -> Path:
        return self.home / "workspace" / self.run_id

    @property
    def repo_dir(self) -> Path:
        return self.workspace_dir / "repo"

    @property
    def tester_worktree(self) -> Path:
        return self.workspace_dir / "wt" / "_tester"

    def task_worktree(self, task_id: str) -> Path:
        return self.workspace_dir / "wt" / _safe_part(task_id, "task id")

    @property
    def gate_worktree(self) -> Path:
        return self.workspace_dir / "gate"

    @property
    def red_worktree(self) -> Path:
        return self.workspace_dir / "red"

    # runs/<run_id>/
    @property
    def run_dir(self) -> Path:
        return self.home / "runs" / self.run_id

    def _file(self, name: str) -> Path:
        return self.run_dir / name

    ticket_md = _run_file("ticket.md")
    repo_map_md = _run_file("repo_map.md")
    commands_json = _run_file("commands.json")
    baseline_json = _run_file("baseline.json")
    spec_md = _run_file("spec.md")
    acceptance_json = _run_file("acceptance.json")
    plan_json = _run_file("plan.json")
    state_json = _run_file("state.json")
    events_jsonl = _run_file("events.jsonl")
    status_md = _run_file("status.md")
    status_log = _run_file("status.log")
    questions_jsonl = _run_file("questions.jsonl")
    answers_jsonl = _run_file("answers.jsonl")
    decisions_md = _run_file("decisions.md")
    summary_md = _run_file("summary.md")
    report_json = _run_file("report.json")
    stop_file = _run_file("STOP")
    change_requests_dir = _run_file("change_requests")
    lock_file = _run_file("run.lock")
    hidden_tests_dir = _run_file("hidden_tests")
    tasks_dir = _run_file("tasks")
    transcripts_dir = _run_file("transcripts")
    screenshots_dir = _run_file("screenshots")

    @property
    def manifest_json(self) -> Path:
        return self.hidden_tests_dir / "manifest.json"

    @property
    def ui_checks_json(self) -> Path:
        return self.hidden_tests_dir / "ui_checks.json"

    @property
    def hidden_files_dir(self) -> Path:
        return self.hidden_tests_dir / "files"

    def task_dir(self, task_id: str) -> Path:
        return self.tasks_dir / _safe_part(task_id, "task id")

    def builder_report_json(self, task_id: str, run: int) -> Path:
        return self.task_dir(task_id) / f"run-{run}" / "builder_report.json"

    def task_gate_json(self, task_id: str, run: int) -> Path:
        return self.task_dir(task_id) / f"run-{run}" / "gate.json"

    def review_json(self, task_id: str, n: int) -> Path:
        return self.task_dir(task_id) / f"review-{n}.json"

    def final_gate_json(self, n: int) -> Path:
        return self._file(f"final_gate-{n}.json")

    def transcript(self, role: str, ident: str, n: int) -> Path:
        """``transcripts/<role>-<task_id|station>-<n>.jsonl``."""
        name = f"{_safe_part(role, 'role')}-{_safe_part(ident, 'task or station')}-{n}.jsonl"
        return self.transcripts_dir / name

    # state
    def save_state(self, state: RunState) -> RunState:
        """Stamp ``updated_at`` and write state.json atomically. Orchestrator only."""
        state = state.model_copy(update={"updated_at": datetime.now(timezone.utc)})
        atomic_write_json(self.state_json, state)
        return state

    def load_state(self) -> RunState:
        return read_model(self.state_json, RunState)


# --- run lock -------------------------------------------------------------

LOCK_WAIT_SECONDS = 1.0  # rides out a dashboard's liveness probe (it holds the lock for microseconds)


# Windows locks are mandatory: lock one byte far past the pid so the file stays readable.
_WIN_LOCK_OFFSET = 1 << 30


def _try_lock(handle: IO[str]) -> bool:
    """Exclusive, non-blocking lock on ``handle``; False if another handle holds it.
    Released by ``_unlock``, by closing the handle, or when the process exits."""
    if os.name == "nt":
        os.lseek(handle.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(handle: IO[str]) -> None:
    if os.name == "nt":
        os.lseek(handle.fileno(), _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


class RunBusy(Exception):
    """Another process is working on this run (it holds ``run.lock``)."""


def lock_run(store: RunStore, wait: float = LOCK_WAIT_SECONDS) -> IO[str]:
    """Take the run's exclusive lock (``flock``, or ``msvcrt.locking`` on Windows, on ``run.lock``) and return the open
    file: keep it open while working on the run, close it to release. The OS
    releases it when the process exits, so a killed run is never left locked.
    Raises ``RunBusy`` if another process still holds it after ``wait`` seconds."""
    handle = open(store.lock_file, "a+", encoding="utf-8")
    deadline = time.monotonic() + wait
    while not _try_lock(handle):
        if time.monotonic() >= deadline:
            handle.close()
            raise RunBusy(f"run {store.run_id} is already running in another process")
        time.sleep(0.05)
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def run_is_live(store: RunStore) -> bool:
    """True while a process holds the run's lock (a ``factory run`` is working on it)."""
    try:
        handle = open(store.lock_file, encoding="utf-8")  # read-only probe: never creates or writes
    except FileNotFoundError:
        return False
    with handle:
        if not _try_lock(handle):
            return True
        _unlock(handle)
    return False
