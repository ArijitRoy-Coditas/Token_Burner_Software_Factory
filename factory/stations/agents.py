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
from dataclasses import dataclass, replace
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
from factory.tools.context import AfterWrite, DependencyHandler, EventSink, ToolContext

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
KICKOFF = "Begin now. Use your tools to do the work, then call finish with your result."
# A finish-only job has no tools to "use": say so, or the model calls read_file,
# is denied, and may report the file as missing (§23.27).
FINISH_ONLY_KICKOFF = ("Begin now. Everything you need is already in the prompt above; this job has no "
                       "repository tools. Call finish with your result.")
MAX_STATION_REPAIRS = 2
MAX_REPAIR_CONTEXT_CHARS = 20000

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
    after_write: AfterWrite | None = None,
    finish_only_repair: bool = False,
    finish_only: bool = False,
    qa_session: object | None = None,
    kickoff: str | None = None,
    max_files_read: int | None = None,
) -> AgentOutcome:
    """Render, run and (station-level) repair one agent job."""
    limits = config.limits
    system = render(load_prompt(role), {"project_notes": config.project.notes.strip(), **dict(template_vars)})
    user = kickoff or (FINISH_ONLY_KICKOFF if finish_only else KICKOFF)
    repairs = 0
    last: AgentOutcome | None = None
    while True:
        n = transcript_start + repairs
        job = AgentJob(
            role=role, run_id=store.run_id, task_id=task_id, model=model,
            system_prompt=system, user_prompt=user,
            workdir=workdir, write_base=write_base,
            tools=["finish"] if finish_only or (repairs and finish_only_repair) else _tools(role, commands, task_check),
            max_steps=max_steps, output_model=output_model, output_path=None,
            transcript_path=store.transcript(role, transcript_ident, n),
            max_calls_per_step=limits.agent_max_calls_per_step, max_files_read=max_files_read,
        )

        def factory(j: AgentJob, _ctx=(commands, task_check, env, diff_base, dependency_handler, events,
                                       after_write, qa_session)) -> ToolContext:
            cmds, chk, e, base, dep, ev, hook, qa = _ctx
            return ToolContext(
                job=j, commands=cmds, task_check=chk, env=e,
                command_timeout_s=limits.command_timeout_seconds,
                tool_output_max_lines=limits.tool_output_max_lines,
                read_file_max_lines=limits.read_file_max_lines,
                diff_base=base, dependency_handler=dep, events=ev, after_write=hook, qa=qa,
            )

        engine = NativeEngine(client, factory)
        result = engine.run(job)
        if last is not None:
            prev = last.result
            result = replace(result, steps=prev.steps + result.steps,
                             tokens_in=prev.tokens_in + result.tokens_in,
                             tokens_out=prev.tokens_out + result.tokens_out,
                             cost_usd=prev.cost_usd + result.cost_usd,
                             duration_s=prev.duration_s + result.duration_s)
        outcome = AgentOutcome(result=result, output=result.output, repairs=repairs)
        last = outcome
        if result.output is None or extra_validate is None:
            return outcome
        errors = extra_validate(result.output)
        if not errors:
            return outcome
        if repairs >= MAX_STATION_REPAIRS:
            # Do not report a successful native finish or an empty failure reason
            # when the station's semantic check ultimately rejected the payload.
            reason = f"station validation rejected {len(errors)} item(s) after {repairs} repairs"
            return AgentOutcome(result=replace(result, status="invalid_output", output=None, error=reason),
                                output=None, repairs=repairs)
        repairs += 1
        kickoff = FINISH_ONLY_KICKOFF if finish_only else KICKOFF
        previous = ""
        if finish_only_repair:
            kickoff = ("Repair the validation errors below and call finish with the full corrected result. "
                       "Keep unaffected fields. Copy quoted text verbatim from the supplied ticket, "
                       "including capitalization; no repository tools are needed for this repair.")
            payload = result.output.model_dump_json().replace("<", r"\u003c").replace(">", r"\u003e")
            if len(payload) <= MAX_REPAIR_CONTEXT_CHARS:
                previous = '\n\n<data source="previous-result">' + payload + "</data>"
        user = kickoff + "\n\nYour previous result was rejected:\n" + "\n".join(f"- {e}" for e in errors) + previous
    return last  # pragma: no cover


def _tools(role: str, commands: Commands | None, task_check: str | None) -> list[str]:
    """The role's tools, without ``run`` when nothing in commands.json can be run
    (an empty project): offering it only earns denials (§23.15)."""
    from factory.tools.registry import tools_for_role
    from factory.tools.run import runnable_names

    tools = tools_for_role(role)
    if "run" in tools and not runnable_names(commands, task_check):  # install counts (new project)
        tools = [t for t in tools if t != "run"]
    return tools
