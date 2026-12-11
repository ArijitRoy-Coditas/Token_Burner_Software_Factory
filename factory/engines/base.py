"""Engine interface (SPEC §8.1). Engines run one agent job and return its result."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel

AgentStatus = Literal["done", "invalid_output", "budget_exceeded", "error"]


class StopRequested(Exception):
    """The run's STOP file appeared (dashboard Stop / ``factory stop``). Raised by an
    engine before its next model call; the orchestrator ends the run gracefully and
    it stays resumable, like a kill at the same point (§15, §23.20)."""


@dataclass
class AgentJob:
    role: str  # mapper|analyst|tester|planner|builder|reviewer|fixer
    run_id: str
    task_id: str | None
    model: str  # logical model name from config
    system_prompt: str  # from prompts/<role>.md, rendered
    user_prompt: str  # rendered inputs
    workdir: Path  # where read paths resolve (role-specific, §8.4)
    write_base: Path | None  # where write paths resolve; None = read-only
    tools: list[str]  # from the permission matrix (§8.4)
    max_steps: int
    output_model: type[BaseModel] | None  # pydantic model the final answer must match
    output_path: Path | None
    transcript_path: Path | None = None  # where the engine writes the step-by-step transcript
    stop_file: Path | None = None  # when it exists, stop before the next model call (StopRequested)

    @property
    def stop_requested(self) -> bool:
        return self.stop_file is not None and self.stop_file.exists()

    @property
    def read_only(self) -> bool:
        return self.write_base is None


@dataclass
class AgentResult:
    status: AgentStatus
    output: BaseModel | None
    transcript_path: Path
    steps: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    duration_s: float
    error: str | None


@runtime_checkable
class Engine(Protocol):
    def run(self, job: AgentJob) -> AgentResult: ...
