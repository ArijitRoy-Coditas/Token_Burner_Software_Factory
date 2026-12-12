"""The native agent loop (SPEC §8.2).

One job = one conversation. Each step calls the model with the role's tools
(native tool mode), executes any tool calls through the registry, and ends when
the model calls ``finish`` with arguments that validate against the role's output
model. Up to 2 finish repairs are allowed; a ``ContextTooLargeForProvider`` is
caught and the context trimmed before retrying; a step with no tool call gets a
reminder. The whole conversation is written to a redacted JSONL transcript
(assistant records also carry ``model`` and the model's ``reasoning``, for the
dashboard's Agent activity view; neither is sent back to the model).

Provider rejections (§9.2): a ``ToolCallRejected`` (the provider refused the
model's tool call) costs a step and is retried with the provider's message as a
user turn (a made-up tool name gets the list of real tool names instead); the
MAX_REJECTED_IN_A_ROW-th rejection in a row ends the job. When the provider sends
the rejected output (Groq's ``failed_generation``) and it holds finish arguments
(a rejected finish, or a made-up name such as 'json'), it is handled as a finish
call instead: our own validation accepts it or tells the model what is wrong. Any other ``ModelCallFailed`` ends
the job with that error. ``ModelUnavailable`` (an outage) propagates to the
orchestrator, which escalates (§16 a).

Repeats (§8.2): a tool call identical (normalised) to the previous one, or a
non-writing call whose result equals the previous result, is answered with REPEAT_MESSAGE instead
of its result (an identical call is not run again). The MAX_REPEATS-th repeat
in a job ends it.

Bounds (§23.40, live run 20261212-021553): a reply's tool calls beyond
``job.max_calls_per_step`` are answered NOT_RUN (finish is always handled). A
read-only call (read_file, list_files, search) identical to one already answered
in this job gets ALREADY_HAVE while its result is still in context; once that
result was trimmed it may run once more, then READ_TOO_OFTEN. A write clears this
memory (files may have changed). read_file of a new path past
``job.max_files_read`` distinct files gets FILE_CAP. None of these count as
repeats or denials. With STEPS_WARNING steps or fewer left the model is told how
many remain, and the last step offers only the finish tool.
"""

import posixpath
import re

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from factory import secrets
from factory.engines.base import AgentJob, AgentResult, AgentStatus
from factory.engines.prompts import append_common_blocks
from factory.llm.client import (
    ChatResponse,
    ContextTooLargeForProvider,
    LLMClient,
    Message,
    ModelCallFailed,
    ModelUnavailable,
    ToolCall,
    ToolCallRejected,
    trim_tool_results,
)
from factory.llm.pricing import estimate_prompt_tokens
from factory.runstore import atomic_write_json
from factory.tools.context import ToolContext
from factory.tools.registry import WRITE_TOOLS, Registry, resolve_alias, tool_schemas

MAX_REPAIRS = 2  # finish-argument repairs before giving up (§8.2)
MAX_DENIALS = 5  # denied tool calls in one job before the job errors (§8.4)
TRIM_THRESHOLD = 0.7  # trim when estimated tokens exceed this fraction of context (§8.2)
TRIM_KEEP_LAST = 6
MAX_TOOL_RESULT_CHARS = 16000
NUDGE = "You did not call a tool. Use a tool or call finish."
REPEAT_MESSAGE = "You already have this result; use it or finish."
MAX_REPEATS = 4  # the 4th repeated tool call in a job ends it
REJECTED_TOOL_CALL = ("The provider rejected your last tool call before it ran:\n{detail}\n"
                      "Call the tool again with arguments that match its schema exactly, or call finish.")
UNKNOWN_TOOL_CALL = ("The provider rejected your last tool call before it ran: there is no tool named {name!r}.\n"
                     "Call one of these tools by its exact name: {names}.\n"
                     "When you have your result, call finish with the result as its arguments; "
                     "do not write it as text or as a tool named 'json' or 'commentary'.")
UNPARSED_REPLY = ("The provider could not read your last reply as a tool call.\n"
                  "Reply with exactly one tool call: a tool name from this list and JSON arguments: {names}.\n"
                  "To return your result, call finish with it as the arguments.")
MAX_REJECTED_IN_A_ROW = 3  # the 3rd rejected tool call in a row ends the job
READ_TOOLS = frozenset({"read_file", "list_files", "search"})
MAX_READS_OF_SAME_CALL = 2  # a trimmed result may be fetched once more
STEPS_WARNING = 2  # warn the model when this many steps or fewer are left
NOT_RUN = ("Not run: at most {limit} tool calls run per step and this was call {n}. "
           "Make fewer calls at a time; ask again next step if you still need it.")
ALREADY_HAVE = "Not run: you already have this result (above). Use it or call finish."
READ_TOO_OFTEN = ("Not run: you fetched this {times} times already. "
                  "Work from what you learned, or call finish.")
FILE_CAP = ("Not run: you have read {limit} files, the most this job may read. "
            "Use what you have learned and call finish.")
STEPS_LEFT = ("Step budget: {left} step(s) left. Call finish now with what you have; "
              "on the last step only the finish tool is offered.")
_UNKNOWN_TOOL_RE = re.compile(r"attempted to call tool '([^']+)' which was not in request\.tools")
_UNPARSED_RE = re.compile(r"could not be parsed|output_parse_failed", re.I)
_SCHEMA_TOOL_RE = re.compile(r"parameters for tool (\S+) did not match schema")

ContextFactory = Callable[[AgentJob], ToolContext]


@dataclass
class _State:
    repairs: int = 0
    denials: int = 0
    repeats: int = 0
    rejected_in_a_row: int = 0
    last_call: str | None = None  # normalised signature of the previous tool call
    last_result: str | None = None
    seen_reads: dict[str, tuple[int, int]] = field(default_factory=dict)  # signature -> (message index, times run)
    files_read: set[str] = field(default_factory=set)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    messages: list[Message] = field(default_factory=list)


class _Transcript:
    """Appends one redacted JSON record per message to the job's transcript file."""

    def __init__(self, path: Path | None):
        self.path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        record = {**record, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        line = json.dumps(secrets.redact_obj(record), ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


class NativeEngine:
    """Runs agent jobs with our own loop (SPEC §8.2)."""

    def __init__(
        self,
        client: LLMClient,
        context_factory: ContextFactory,
        *,
        registry: Registry | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.client = client
        self.context_factory = context_factory
        self.registry = registry or Registry()
        self._clock = clock

    def run(self, job: AgentJob) -> AgentResult:
        start = self._clock()
        ctx = self.context_factory(job)
        transcript = _Transcript(job.transcript_path)
        model_cfg = self.client.config.models.get(job.model)
        schemas = tool_schemas(job.tools, job.output_model,
                               structured_finish=bool(model_cfg and model_cfg.structured_finish_schema))
        system = append_common_blocks(
            job.system_prompt, job.tools, read_file_max_lines=ctx.read_file_max_lines
        )
        state = _State(messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": job.user_prompt},
        ])
        for message in state.messages:
            transcript.write(message)

        context_tokens = self._context_tokens(job.model)
        steps = 0
        while steps < job.max_steps:
            left = job.max_steps - steps
            step_schemas = schemas[-1:] if left == 1 and schemas else schemas  # finish is last
            try:
                resp = self._chat(job, state.messages, step_schemas)
            except ContextTooLargeForProvider:
                if trim_tool_results(state.messages, TRIM_KEEP_LAST) == 0:
                    return self._result(job, "error", None, steps, state, start,
                                        "context too large for the provider and nothing to trim")
                continue
            except ModelUnavailable:
                # every model failed: not this job's fault. The orchestrator escalates
                # (§16 a) instead of counting a failed builder run or failing the station.
                raise
            except ToolCallRejected as exc:
                steps += 1  # a rejected tool call is a normal step
                salvaged = _salvaged_finish(exc, schemas, job.output_model, steps)
                if salvaged is not None:  # check the rejected finish ourselves (§23.13)
                    state.rejected_in_a_row = 0
                    message = _call_message(salvaged)
                    state.messages.append(message)
                    transcript.write(message)
                    result = self._handle_calls(job, ctx, state, [salvaged], transcript, steps, start)
                    if result is not None:
                        return result
                    continue
                state.rejected_in_a_row += 1
                if state.rejected_in_a_row >= MAX_REJECTED_IN_A_ROW:
                    return self._result(job, "error", None, steps, state, start,
                                        f"the provider rejected the model's tool call {state.rejected_in_a_row} "
                                        f"times in a row: {exc.detail}")
                note: Message = {"role": "user", "content": _rejection_note(exc.detail, schemas)}
                state.messages.append(note)
                transcript.write(note)
                continue
            except ModelCallFailed as exc:
                return self._result(job, "error", None, steps, state, start, str(exc))
            state.rejected_in_a_row = 0
            steps += 1
            self._account(state, resp)
            state.messages.append(resp.message)
            transcript.write(_with_extras(resp))

            if resp.tool_calls:
                result = self._handle_calls(job, ctx, state, resp.tool_calls, transcript, steps, start)
                if result is not None:
                    return result
            else:
                nudge: Message = {"role": "user", "content": NUDGE}
                state.messages.append(nudge)
                transcript.write(nudge)
            left = job.max_steps - steps
            if 0 < left <= STEPS_WARNING:
                note: Message = {"role": "user", "content": STEPS_LEFT.format(left=left)}
                state.messages.append(note)
                transcript.write(note)
            self._maybe_trim(state.messages, schemas, context_tokens)
        return self._result(job, "budget_exceeded", None, steps, state, start,
                            f"reached max_steps ({job.max_steps}) without finishing")

    # -- steps ---------------------------------------------------------------

    def _chat(self, job: AgentJob, messages: list[Message], schemas: list[dict[str, Any]]) -> ChatResponse:
        return self.client.chat(
            job.model, messages, schemas, "native",
            role=job.role, run_id=job.run_id, task=job.task_id, station=job.role,
        )

    def _handle_calls(
        self, job: AgentJob, ctx: ToolContext, state: _State, calls: list[ToolCall],
        transcript: _Transcript, steps: int, start: float,
    ) -> AgentResult | None:
        finished = False
        output: BaseModel | None = None
        ran = 0
        for call in calls:
            signature = _signature(call)
            if call.name != FINISH_NAME and signature is not None and signature == state.last_call:
                state.repeats += 1  # identical to the previous call: not run again
                self._append_tool_result(state.messages, call, REPEAT_MESSAGE, transcript)
                continue
            if call.name != FINISH_NAME:
                ran += 1
                bounded = self._bounded(job, state, call, signature, ran)
                if bounded is not None:
                    self._append_tool_result(state.messages, call, bounded, transcript)
                    continue
            remembered = False
            outcome = self.registry.execute(call, ctx)
            if outcome.is_finish:
                obj, error = _validate_finish(job.output_model, outcome.finish_args or {})
                if error is not None:
                    state.repairs += 1
                    content = f"Your finish arguments are invalid:\n{error}\nFix them and call finish again."
                else:
                    finished = True
                    output = obj
                    content = "finish accepted."
            else:
                content = outcome.content
                if outcome.denied:
                    state.denials += 1  # denials have their own limit (MAX_DENIALS), not repeats
                else:
                    # A write is never a repeat by its result: two different edits may both
                    # answer "edited app.py" (live run 20261212-010915, §23.36).
                    if (call.name not in WRITE_TOOLS and state.last_result is not None
                            and content == state.last_result):
                        state.repeats += 1  # same result as the previous call
                        content = REPEAT_MESSAGE
                    else:
                        state.last_result = content
                    state.last_call = signature
                    remembered = self._remember(state, call, signature)
            self._append_tool_result(state.messages, call, content, transcript)
            if remembered and signature is not None:
                _, times = state.seen_reads[signature]
                state.seen_reads[signature] = (len(state.messages) - 1, times)

        if finished:
            self._write_output(job, output)
            return self._result(job, "done", output, steps, state, start, None)
        if state.repairs > MAX_REPAIRS:
            return self._result(job, "invalid_output", None, steps, state, start,
                                f"finish arguments still invalid after {MAX_REPAIRS} repairs")
        if state.denials >= MAX_DENIALS:
            return self._result(job, "error", None, steps, state, start,
                                f"too many denied tool calls ({state.denials})")
        if state.repeats >= MAX_REPEATS:
            return self._result(job, "error", None, steps, state, start,
                                f"repeated the same tool call or result {state.repeats} times; stopped the job")
        return None

    def _bounded(
        self, job: AgentJob, state: _State, call: ToolCall, signature: str | None, n: int
    ) -> str | None:
        """The "not run" answer for a call over this job's bounds, or None to run it."""
        if n > job.max_calls_per_step:
            return NOT_RUN.format(limit=job.max_calls_per_step, n=n)
        name = _tool_name(call)
        if name in READ_TOOLS and signature is not None and signature in state.seen_reads:
            index, times = state.seen_reads[signature]
            if not _is_trimmed(state.messages, index):
                return ALREADY_HAVE
            if times >= MAX_READS_OF_SAME_CALL:
                return READ_TOO_OFTEN.format(times=times)
        if name == "read_file" and job.max_files_read is not None:
            path = _call_path(call)
            if path is not None and path not in state.files_read and len(state.files_read) >= job.max_files_read:
                return FILE_CAP.format(limit=job.max_files_read)
        return None

    def _remember(self, state: _State, call: ToolCall, signature: str | None) -> bool:
        """Record a call that ran (not denied): reads for the repeat bounds; a write
        forgets earlier reads, since files may have changed. True if a read was
        recorded (its result's message index is set once appended)."""
        name = _tool_name(call)
        if name in WRITE_TOOLS:
            state.seen_reads.clear()
            return False
        if name not in READ_TOOLS or signature is None:
            return False
        _, times = state.seen_reads.get(signature, (-1, 0))
        state.seen_reads[signature] = (-1, times + 1)
        if name == "read_file":
            path = _call_path(call)
            if path is not None:
                state.files_read.add(path)
        return True

    def _append_tool_result(
        self, messages: list[Message], call: ToolCall, content: str, transcript: _Transcript
    ) -> None:
        message: Message = {"role": "tool", "tool_call_id": call.id, "content": _truncate(content)}
        messages.append(message)
        transcript.write(message)

    # -- bookkeeping ---------------------------------------------------------

    def _account(self, state: _State, resp: ChatResponse) -> None:
        state.tokens_in += resp.tokens_in
        state.tokens_out += resp.tokens_out
        state.cost_usd += resp.cost_usd

    def _context_tokens(self, model: str) -> int:
        cfg = self.client.config.models.get(model)
        return cfg.context if cfg else 8000

    def _maybe_trim(self, messages: list[Message], schemas: list[dict[str, Any]], context_tokens: int) -> None:
        """Replace the oldest tool results until the estimate is back under 70% (§8.2)."""
        budget = int(context_tokens * TRIM_THRESHOLD)
        if estimate_prompt_tokens(messages, schemas) <= budget:
            return
        protected = set(range(max(0, len(messages) - TRIM_KEEP_LAST), len(messages)))
        labels = _call_labels(messages)
        for i, message in enumerate(messages):
            if i in protected or message.get("role") != "tool":
                continue
            content = message.get("content")
            if isinstance(content, str) and content.startswith("[trimmed:"):
                continue
            label = labels.get(message.get("tool_call_id"), "tool")
            messages[i] = {**message, "content": f"[trimmed: {label}]"}
            if estimate_prompt_tokens(messages, schemas) <= budget:
                return

    def _write_output(self, job: AgentJob, output: BaseModel | None) -> None:
        if job.output_path is not None and output is not None:
            atomic_write_json(job.output_path, output)

    def _result(
        self, job: AgentJob, status: AgentStatus, output: BaseModel | None, steps: int,
        state: _State, start: float, error: str | None,
    ) -> AgentResult:
        return AgentResult(
            status=status,
            output=output,
            transcript_path=job.transcript_path or Path(),
            steps=steps,
            tokens_in=state.tokens_in,
            tokens_out=state.tokens_out,
            cost_usd=state.cost_usd,
            duration_s=self._clock() - start,
            error=error,
        )


# --- helpers ----------------------------------------------------------------

FINISH_NAME = "finish"
_PATH_KEYS = frozenset({"path", "glob"})


def _salvaged_finish(
    exc: ToolCallRejected, schemas: list[dict[str, Any]], output_model: type[BaseModel] | None, step: int
) -> ToolCall | None:
    """A call rebuilt from the provider's ``failed_generation``, or None: a made-up
    name that maps onto one of the job's tools (``repo_browser.print_tree`` →
    ``list_files``, run by the registry under its own name), or a finish call
    for a rejected ``finish`` or made-up name whose arguments name at least one
    field of the role's output model."""
    if not exc.failed_generation:
        return None
    tools = {s.get("function", {}).get("name") for s in schemas} - {FINISH_NAME}
    named = _SCHEMA_TOOL_RE.search(exc.detail) or _UNKNOWN_TOOL_RE.search(exc.detail)
    if named is not None and named.group(1) in tools:
        return None  # a real tool called badly: the provider's message is the right answer
    obj = _json_in(exc.failed_generation)
    if isinstance(obj, list) and len(obj) == 1:
        obj = obj[0]
    name = named.group(1) if named is not None else None
    if isinstance(obj, dict) and isinstance(obj.get("name"), str) and ("arguments" in obj or "parameters" in obj):
        name = obj["name"]
        if name in tools:
            return None
        args = obj.get("arguments", obj.get("parameters"))
        args = _json_in(args) if isinstance(args, str) else args
    else:
        args = obj
    if not isinstance(args, dict):
        return None
    alias = resolve_alias(name, args) if name and name != FINISH_NAME else None
    if alias is not None and alias[0] in tools:
        return ToolCall(id=f"salvaged-{step}", name=name, arguments=json.dumps(args, ensure_ascii=False))
    if output_model is None or not set(args) & set(output_model.model_fields):
        return None
    return ToolCall(id=f"salvaged-{step}", name=FINISH_NAME, arguments=json.dumps(args, ensure_ascii=False))


def _json_in(text: str) -> Any:
    """The JSON value in ``text``, or the outermost {...} inside it; None if neither parses."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def _with_extras(resp: ChatResponse) -> dict[str, Any]:
    """The transcript record of a reply: the message plus, for people only, the
    model that answered and its reasoning (never sent back to the model)."""
    record: dict[str, Any] = {**resp.message, "model": resp.model}
    if resp.reasoning:
        record["reasoning"] = resp.reasoning
    return record


def _call_message(call: ToolCall) -> Message:
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}]}


def _rejection_note(detail: str, schemas: list[dict[str, Any]]) -> str:
    """The user turn after a rejected tool call. A made-up tool name (gpt-oss leaks
    its channel names, e.g. 'commentary' or 'json') gets the exact tool names."""
    names = ", ".join(n for n in (s.get("function", {}).get("name") for s in schemas) if n)
    if _UNPARSED_RE.search(detail):
        return UNPARSED_REPLY.format(names=names)
    unknown = _UNKNOWN_TOOL_RE.search(detail)
    if unknown is None:
        return REJECTED_TOOL_CALL.format(detail=detail)
    return UNKNOWN_TOOL_CALL.format(name=unknown.group(1), names=names)


def _signature(call: ToolCall) -> str | None:
    """The call's name + arguments, normalised (key order, ``./x`` vs ``x/``,
    whitespace around strings); None if the arguments are not a JSON object."""
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(args, dict):
        return None
    norm: dict[str, Any] = {}
    for key, value in args.items():
        if isinstance(value, str):
            value = value.strip()
            if key in _PATH_KEYS:
                value = posixpath.normpath(value) if value else "."
        norm[key] = value
    if call.name == "list_files":
        norm.setdefault("path", ".")
    return call.name + json.dumps(norm, sort_keys=True, ensure_ascii=False)


def _validate_finish(
    output_model: type[BaseModel] | None, args: dict[str, Any]
) -> tuple[BaseModel | None, str | None]:
    """(instance, None) on success, (None, error text) on a validation failure."""
    if output_model is None:
        return None, None
    try:
        return output_model.model_validate(args), None
    except ValidationError as exc:
        return None, _format_validation(exc)


def _format_validation(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"]) or "(root)"
        msg = str(error["msg"]).removeprefix("Value error, ")
        lines.append(f"- {loc}: {msg}")
    return "\n".join(lines)


def _tool_name(call: ToolCall) -> str:
    """Our name for the call's tool (a known foreign alias mapped back)."""
    alias = resolve_alias(call.name, {})
    return alias[0] if alias else call.name


def _is_trimmed(messages: list[Message], index: int) -> bool:
    if not 0 <= index < len(messages):
        return True
    content = messages[index].get("content")
    return isinstance(content, str) and content.startswith("[trimmed")


def _call_path(call: ToolCall) -> str | None:
    """read_file's path, normalised as in _signature; None if absent or unparsable."""
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, TypeError):
        return None
    path = args.get("path") if isinstance(args, dict) else None
    if not isinstance(path, str) or not path.strip():
        return None
    return posixpath.normpath(path.strip())


def _call_labels(messages: list[Message]) -> dict[Any, str]:
    labels: dict[Any, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            labels[call.get("id")] = str(function.get("name", "tool"))
    return labels


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… (truncated, {len(text) - limit} more characters)"
