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

Repeats (§8.2): a tool call identical (normalised) to the previous one, or one
whose result equals the previous result, is answered with REPEAT_MESSAGE instead
of its result (an identical call is not run again). The MAX_REPEATS-th repeat
in a job ends it.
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
    prompt_window,
    tool_call_labels,
    trim_tool_results,
)
from factory.llm.pricing import CHARS_PER_TOKEN, estimate_prompt_tokens
from factory.runstore import atomic_write_json
from factory.tools.context import ToolContext
from factory.tools.registry import Registry, resolve_alias, tool_schemas

MAX_REPAIRS = 2  # finish-argument repairs before giving up (§8.2)
MAX_DENIALS = 5  # denied tool calls in one job before the job errors (§8.4)
TRIM_THRESHOLD = 0.7  # trim when estimated tokens exceed this fraction of the window (§8.2)
TRIM_KEEP_LAST = 6
MAX_TOOL_RESULT_CHARS = 16000
RESULT_SHARE = 4  # one tool result may use at most 1/RESULT_SHARE of the prompt budget
WRITE_ARG_KEYS = frozenset({"content", "search", "replace"})  # write_file / edit_file payloads
KEEP_ARG_CHARS = 200  # shorter payloads are not worth trimming
NUDGE = "You did not call a tool. Use a tool or call finish."
REPEAT_MESSAGE = "You already have this result; use it or finish."
MAX_REPEATS = 4  # the 4th repeated tool call in a job ends it
# Two different edits both answer "edited <path> (1 replacement)": a same result there is progress.
WRITE_TOOLS = frozenset({"write_file", "edit_file"})
REJECTED_TOOL_CALL = ("The provider rejected your last tool call before it ran:\n{detail}\n"
                      "Your only tools are: {tools}. Call one of them with arguments that match its "
                      "schema exactly; to return your answer, call finish.")
UNKNOWN_TOOL_CALL = ("The provider rejected your last tool call before it ran: there is no tool named {name!r}.\n"
                     "Call one of these tools by its exact name: {names}.\n"
                     "When you have your result, call finish with the result as its arguments; "
                     "do not write it as text or as a tool named 'json' or 'commentary'.")
UNPARSED_REPLY = ("The provider could not read your last reply as a tool call.\n"
                  "Reply with exactly one tool call: a tool name from this list and JSON arguments: {names}.\n"
                  "To return your result, call finish with it as the arguments.")
MAX_REJECTED_IN_A_ROW = 3  # the 3rd rejected tool call in a row ends the job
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
        schemas = tool_schemas(job.tools, job.output_model)
        system = append_common_blocks(
            job.system_prompt, job.tools, read_file_max_lines=ctx.read_file_max_lines
        )
        state = _State(messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": job.user_prompt},
        ])
        for message in state.messages:
            transcript.write(message)

        budget = self._prompt_budget(job.model)
        result_chars = min(MAX_TOOL_RESULT_CHARS, budget * CHARS_PER_TOKEN // RESULT_SHARE)
        steps = 0
        while steps < job.max_steps:
            try:
                resp = self._chat(job, state.messages, schemas)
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
                result = self._handle_calls(job, ctx, state, resp.tool_calls, transcript, steps, start,
                                            result_chars)
                if result is not None:
                    return result
            else:
                nudge: Message = {"role": "user", "content": resp.tool_error or NUDGE}
                state.messages.append(nudge)
                transcript.write(nudge)
            self._maybe_trim(state.messages, schemas, budget)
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
        transcript: _Transcript, steps: int, start: float, result_chars: int = MAX_TOOL_RESULT_CHARS,
    ) -> AgentResult | None:
        finished = False
        output: BaseModel | None = None
        for call in calls:
            signature = _signature(call)
            if call.name != FINISH_NAME and signature is not None and signature == state.last_call:
                state.repeats += 1  # identical to the previous call: not run again
                self._append_tool_result(state.messages, call, REPEAT_MESSAGE, transcript, result_chars)
                continue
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
                    if call.name not in WRITE_TOOLS and content == state.last_result:
                        state.repeats += 1  # same result as the previous call
                        content = REPEAT_MESSAGE
                    else:
                        state.last_result = content
                    state.last_call = signature
            self._append_tool_result(state.messages, call, content, transcript, result_chars)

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

    def _append_tool_result(
        self, messages: list[Message], call: ToolCall, content: str, transcript: _Transcript,
        limit: int = MAX_TOOL_RESULT_CHARS,
    ) -> None:
        message: Message = {"role": "tool", "tool_call_id": call.id, "content": _truncate(content, limit)}
        messages.append(message)
        transcript.write(message)

    # -- bookkeeping ---------------------------------------------------------

    def _account(self, state: _State, resp: ChatResponse) -> None:
        state.tokens_in += resp.tokens_in
        state.tokens_out += resp.tokens_out
        state.cost_usd += resp.cost_usd

    def _prompt_budget(self, model: str) -> int:
        """70% of the smallest window (context or tokens_per_minute) in the model's
        fallback chain (§8.2); the rest is room for the reply. A fallback with a
        smaller window must not receive a prompt sized for the first model."""
        config = self.client.config
        if model not in config.models:
            return int(8000 * TRIM_THRESHOLD)
        window = min(prompt_window(config, m) for m in self.client.fallback_chain(model))
        return int(window * TRIM_THRESHOLD)

    def _maybe_trim(self, messages: list[Message], schemas: list[dict[str, Any]], budget: int) -> None:
        """Oldest first, until the estimate is back under ``budget`` (§8.2): replace
        tool results with ``[trimmed: <tool> <args>]`` and shrink the file payloads of
        earlier write_file/edit_file calls (read_file shows what is on disk)."""
        if estimate_prompt_tokens(messages, schemas) <= budget:
            return
        protected = set(range(max(0, len(messages) - TRIM_KEEP_LAST), len(messages)))
        labels = tool_call_labels(messages)
        for i, message in enumerate(messages):
            if i in protected:
                continue
            if message.get("role") == "tool":
                content = message.get("content")
                if isinstance(content, str) and content.startswith("[trimmed:"):
                    continue
                label = labels.get(message.get("tool_call_id"), "tool")
                messages[i] = {**message, "content": f"[trimmed: {label}]"}
            elif message.get("role") == "assistant" and message.get("tool_calls"):
                calls = [_shrink_write_args(c) for c in message["tool_calls"]]
                if calls == message["tool_calls"]:
                    continue
                messages[i] = {**message, "tool_calls": calls}
            else:
                continue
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
        return REJECTED_TOOL_CALL.format(detail=detail, tools=names)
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


def _shrink_write_args(call: dict[str, Any]) -> dict[str, Any]:
    """The call with long write_file/edit_file payloads replaced by a short note;
    the arguments stay valid JSON. Other calls come back unchanged."""
    function = call.get("function") or {}
    try:
        args = json.loads(function.get("arguments") or "{}")
    except (ValueError, TypeError):
        return call
    if not isinstance(args, dict):
        return call
    changed = False
    for key in WRITE_ARG_KEYS & args.keys():
        value = args[key]
        if isinstance(value, str) and len(value) > KEEP_ARG_CHARS:
            args[key] = f"[trimmed: {len(value)} characters]"
            changed = True
    if not changed:
        return call
    return {**call, "function": {**function, "arguments": json.dumps(args, ensure_ascii=False)}}


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + (f"\n… (truncated, {len(text) - limit} more characters; "
                           "ask for less, e.g. a smaller line range)")
