"""Shared agent-station plumbing.

Every agent station (mapper, analyst, planner, builder) renders its
``prompts/<role>.md`` template, builds an :class:`AgentJob`, runs it through the
native engine with a per-job :class:`ToolContext`, and may apply a *station-level*
repair loop for the semantic checks the output model cannot express
(source-quote substrings §6.3, plan validation §6.5). Model-level repairs (the
output schema) are the engine's job; these are the checks SPEC says "code
validates … and asks for a repair if not".
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel

from factory.config import FactoryConfig
from factory.engines.base import AgentJob, AgentResult
from factory.engines.native import NativeEngine
from factory.engines.prompts import render
from factory.llm.client import LLMClient
from factory.models import Commands
from factory.runstore import RunStore
from factory.tools.context import DependencyHandler, EventSink, ToolContext

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
KICKOFF = "Begin now. Use your tools to do the work, then call finish with your result."
MAX_STATION_REPAIRS = 2

# A station-level validator: given the agent's output, return repair messages (empty = ok).
ExtraValidate = Callable[[BaseModel], list[str]]


@lru_cache(maxsize=None)
def load_prompt(role: str) -> str:
    return (PROMPTS_DIR / f"{role}.md").read_text(encoding="utf-8")


@dataclass
class AgentOutcome:
    result: AgentResult
    output: BaseModel | None
    repairs: int = 0

    @property
    def ok(self) -> bool:
        return self.output is not None


def run_role(
    *,
    client: LLMClient,
    store: RunStore,
    config: FactoryConfig,
    role: str,
    model: str,
    output_model: type[BaseModel],
    template_vars: Mapping[str, object],
    workdir: Path,
    write_base: Path | None,
    env: Mapping[str, str],
    transcript_ident: str,
    task_id: str | None = None,
    max_steps: int,
    commands: Commands | None = None,
    task_check: str | None = None,
    diff_base: str | None = None,
    dependency_handler: DependencyHandler | None = None,
    events: EventSink | None = None,
    extra_validate: ExtraValidate | None = None,
    transcript_start: int = 1,
) -> AgentOutcome:
    """Render, run and (station-level) repair one agent job."""
    limits = config.limits
    system = render(load_prompt(role), dict(template_vars))
    user = KICKOFF
    repairs = 0
    last: AgentOutcome | None = None
    while True:
        n = transcript_start + repairs
        job = AgentJob(
            role=role, run_id=store.run_id, task_id=task_id, model=model,
            system_prompt=system, user_prompt=user,
            workdir=workdir, write_base=write_base, tools=_tools(role),
            max_steps=max_steps, output_model=output_model, output_path=None,
            transcript_path=store.transcript(role, transcript_ident, n),
        )

        def factory(j: AgentJob, _ctx=(commands, task_check, env, diff_base, dependency_handler, events)) -> ToolContext:
            cmds, chk, e, base, dep, ev = _ctx
            return ToolContext(
                job=j, commands=cmds, task_check=chk, env=e,
                command_timeout_s=limits.command_timeout_seconds,
                tool_output_max_lines=limits.tool_output_max_lines,
                read_file_max_lines=limits.read_file_max_lines,
                diff_base=base, dependency_handler=dep, events=ev,
            )

        engine = NativeEngine(client, factory)
        result = engine.run(job)
        outcome = AgentOutcome(result=result, output=result.output, repairs=repairs)
        last = outcome
        if result.output is None or extra_validate is None:
            return outcome
        errors = extra_validate(result.output)
        if not errors:
            return outcome
        if repairs >= MAX_STATION_REPAIRS:
            outcome.output = None  # ran out of repairs: treat as invalid output
            return outcome
        repairs += 1
        user = KICKOFF + "\n\nYour previous result was rejected:\n" + "\n".join(f"- {e}" for e in errors)
    return last  # pragma: no cover


def _tools(role: str) -> list[str]:
    from factory.tools.registry import tools_for_role

    return tools_for_role(role)
