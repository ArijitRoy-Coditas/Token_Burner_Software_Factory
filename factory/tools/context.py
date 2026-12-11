"""The context one tool call runs in (SPEC §8.4).

A station builds a :class:`ToolContext` once per agent job and the registry
passes it to every tool. It bundles the job (workdir, write_base, role), the
run's ``commands.json`` for the ``run`` tool, the scrubbed subprocess env, and
the handful of limits and hooks the tools need.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from factory.engines.base import AgentJob
from factory.models import Commands

# A builder's request_dependency handler: (name, version, reason) -> message shown
# to the model. Installed synchronously by the orchestrator (§10.5); a stub in tests.
DependencyHandler = Callable[[str, str | None, str], str]

# Called after every tool that may change files (write_file, edit_file,
# request_dependency) with a short note such as "write_file app/models.py". The
# builder station uses it to commit a checkpoint, so finished files are in git
# even if the run is killed (§12, §23.16).
AfterWrite = Callable[[str], None]


@dataclass
class ToolContext:
    job: AgentJob
    commands: Commands | None = None  # for the ``run`` tool
    task_check: str | None = None  # the task's ``check`` (e.g. "build" or "test_single:tests/x.py")
    env: Mapping[str, str] = field(default_factory=dict)  # scrubbed env for commands (§10.3)
    command_timeout_s: float = 600.0
    tool_output_max_lines: int = 200
    read_file_max_lines: int = 400
    search_max_matches: int = 100
    diff_base: str | None = None  # git ref the task worktree branched from (§8.4 diff)
    dependency_handler: DependencyHandler | None = None
    events: "EventSink | None" = None  # logs tool_call / tool_denied
    after_write: AfterWrite | None = None  # checkpoint hook (builder only)
    qa: "object | None" = None  # tools.qa.QASession for the QA agent (§23.30)

    @property
    def workdir(self) -> Path:
        return self.job.workdir

    @property
    def write_base(self) -> Path | None:
        return self.job.write_base


class EventSink:
    """Minimal protocol for the event writer the tools log through."""

    def emit(self, type: str, **fields: object) -> object:  # pragma: no cover - typing only
        ...
