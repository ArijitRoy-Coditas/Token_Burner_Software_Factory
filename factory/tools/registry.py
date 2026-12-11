"""Tool registry and the role permission matrix (SPEC §8.4).

``tools_for_role`` is the list a station puts on a job; ``tool_schemas`` turns a
job's tools into OpenAI tool definitions (``finish`` gets the role's output model
as its argument schema). Every schema sent is *relaxed* (``relax_schema``): value
limits a provider could enforce server-side (minimum/maximum, enum, lengths,
patterns, ``additionalProperties: false`` …) are moved into the description text,
so a provider never rejects a request over them; our code enforces them instead
(tool handlers clamp and say so, ``finish`` is validated by pydantic); ``Registry.execute`` dispatches one tool call, enforcing
the matrix and turning any policy :class:`Denied` into ``DENIED: <reason>`` plus a
``tool_denied`` event.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from factory.llm.client import ToolCall
from factory.sandbox.paths import Denied
from factory.tools import diff as diff_tool
from factory.tools import edit as edit_tool
from factory.tools import fs
from factory.tools import run as run_tool
from factory.tools import search as search_tool
from factory.tools.context import ToolContext

FINISH = "finish"

# §8.4 permission matrix: the tools each role may call (every role also has finish).
ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "mapper": ("list_files", "read_file", "search"),
    "analyst": ("list_files", "read_file", "search"),
    "tester": ("list_files", "read_file", "search", "write_file"),
    "tester_recheck": ("list_files", "read_file", "search"),
    "planner": ("list_files", "read_file", "search"),
    "builder": (
        "list_files", "read_file", "search", "write_file", "edit_file",
        "run", "diff", "request_dependency",
    ),
    "reviewer": ("list_files", "read_file", "search", "diff"),
    "fixer": ("list_files", "read_file", "search"),
}

Handler = Callable[[ToolContext, dict[str, Any]], str]


def _request_dependency(ctx: ToolContext, args: dict[str, Any]) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("request_dependency needs a package 'name'")
    version = args.get("version")
    version = version if isinstance(version, str) and version.strip() else None
    reason = args.get("reason")
    reason = reason if isinstance(reason, str) else ""
    if ctx.dependency_handler is None:
        raise Denied("dependency installation is not available in this run")
    return ctx.dependency_handler(name, version, reason)


HANDLERS: dict[str, Handler] = {
    "list_files": fs.list_files,
    "read_file": fs.read_file,
    "write_file": fs.write_file,
    "edit_file": edit_tool.edit_file,
    "search": search_tool.search,
    "run": run_tool.run_command,
    "diff": diff_tool.diff,
    "request_dependency": _request_dependency,
}


def tools_for_role(role: str) -> list[str]:
    """The tool names (including ``finish``) a role may use."""
    if role not in ROLE_TOOLS:
        raise KeyError(f"unknown role {role!r}")
    return [*ROLE_TOOLS[role], FINISH]


@dataclass
class ToolOutcome:
    content: str  # the tool result text to append to the history
    is_finish: bool = False
    finish_args: dict[str, Any] | None = None
    denied: bool = False
    parse_error: bool = False


# --- tool JSON schemas ----------------------------------------------------

_STR = {"type": "string"}
_SCHEMAS: dict[str, dict[str, Any]] = {
    "list_files": {
        "description": "List files as a tree under path (default repo root), depth ≤ 3.",
        "parameters": {
            "type": "object",
            "properties": {"path": _STR, "depth": {"type": "integer", "minimum": 1, "maximum": fs.MAX_DEPTH}},
        },
    },
    "read_file": {
        "description": "Read a file as line-numbered text (max 400 lines per call).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": _STR,
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    },
    "search": {
        "description": "Search file contents with ripgrep; returns file:line:text (max 100).",
        "parameters": {
            "type": "object",
            "properties": {"pattern": _STR, "path": _STR, "glob": _STR},
            "required": ["pattern"],
        },
    },
    "write_file": {
        "description": "Create a new file with the given content. Fails if it already exists.",
        "parameters": {
            "type": "object",
            "properties": {"path": _STR, "content": _STR},
            "required": ["path", "content"],
        },
    },
    "edit_file": {
        "description": "Replace an exact 'search' string (must match once) with 'replace'.",
        "parameters": {
            "type": "object",
            "properties": {"path": _STR, "search": _STR, "replace": _STR},
            "required": ["path", "search", "replace"],
        },
    },
    "run": {
        "description": "Run a named command: build, lint, test_single (with arg), or the task's check.",
        "parameters": {
            "type": "object",
            "properties": {"name": _STR, "arg": _STR},
            "required": ["name"],
        },
    },
    "diff": {
        "description": "Show git diff of the worktree against the task's base commit.",
        "parameters": {"type": "object", "properties": {}},
    },
    "request_dependency": {
        "description": "Ask the orchestrator to install a dependency; it is checked and installed.",
        "parameters": {
            "type": "object",
            "properties": {"name": _STR, "version": _STR, "reason": _STR},
            "required": ["name", "reason"],
        },
    },
}


# JSON-schema keywords a provider may enforce on the model's tool call (Groq does,
# HTTP 400 tool_use_failed). Removed from what we send; see relax_schema.
_LIMIT_KEYS = (
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "format", "minItems", "maxItems", "uniqueItems",
    "minProperties", "maxProperties", "enum", "const",
)
_LIMIT_WORDS = {
    "minimum": "min", "maximum": "max", "exclusiveMinimum": "more than", "exclusiveMaximum": "less than",
    "minLength": "min length", "maxLength": "max length", "minItems": "min items", "maxItems": "max items",
}


def relax_schema(schema: Any) -> Any:
    """A copy of ``schema`` without server-enforceable limits. Each removed limit is
    kept as words in the property's ``description`` (e.g. "max 3", "one of: a, b"),
    so the model still sees it. ``additionalProperties: false`` is dropped too
    (our pydantic models still forbid extra fields)."""
    if isinstance(schema, list):
        return [relax_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    notes: list[str] = []
    for key, value in schema.items():
        if key in _LIMIT_KEYS:
            notes.append(_limit_note(key, value))
        elif key == "additionalProperties" and value is False:
            continue
        elif key in ("properties", "$defs", "definitions", "patternProperties") and isinstance(value, dict):
            out[key] = {k: relax_schema(v) for k, v in value.items()}
        else:
            out[key] = relax_schema(value)
    notes = [n for n in notes if n]
    if notes:
        text = "; ".join(notes)
        out["description"] = f"{out['description']} ({text})" if out.get("description") else text
    return out


def _limit_note(key: str, value: Any) -> str:
    if key == "enum" and isinstance(value, list):
        return "one of: " + ", ".join(json.dumps(v) for v in value)
    if key == "const":
        return f"must be {json.dumps(value)}"
    if key == "pattern":
        return f"pattern {value}"
    if key in ("uniqueItems", "format"):
        return "unique items" if key == "uniqueItems" and value else (f"format {value}" if key == "format" else "")
    word = _LIMIT_WORDS.get(key, key)
    return f"{word} {value}"


def _tool_schema(name: str) -> dict[str, Any]:
    spec = _SCHEMAS[name]
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": spec["description"],
            "parameters": relax_schema(spec["parameters"]),
        },
    }


def finish_schema(output_model: type[BaseModel] | None) -> dict[str, Any]:
    """The ``finish`` tool: its arguments are the role's output model (§8.2)."""
    if output_model is None:
        parameters: dict[str, Any] = {"type": "object", "properties": {}}
    else:
        parameters = relax_schema(output_model.model_json_schema())
    return {
        "type": "function",
        "function": {
            "name": FINISH,
            "description": "Finish the job. Arguments must match the role's output schema.",
            "parameters": parameters,
        },
    }


def tool_schemas(tool_names: list[str], output_model: type[BaseModel] | None) -> list[dict[str, Any]]:
    """OpenAI tool definitions for a job's tools, with ``finish`` last."""
    schemas = [_tool_schema(name) for name in tool_names if name in _SCHEMAS]
    schemas.append(finish_schema(output_model))
    return schemas


# --- dispatch -------------------------------------------------------------


class Registry:
    """Dispatches tool calls for one engine, enforcing the §8.4 matrix."""

    def execute(self, call: ToolCall, ctx: ToolContext) -> ToolOutcome:
        role = ctx.job.role
        allowed = set(ctx.job.tools) & (set(ROLE_TOOLS.get(role, ())) | {FINISH})
        if call.name == FINISH:
            return self._finish(call, ctx)
        if call.name not in allowed:
            return self._deny(ctx, call, f"tool {call.name!r} is not available to role {role!r}")
        if call.name not in HANDLERS:
            return self._deny(ctx, call, f"unknown tool {call.name!r}")
        args, error = _parse_args(call.arguments)
        if error:
            return ToolOutcome(f"error: {error}", parse_error=True)
        try:
            content = HANDLERS[call.name](ctx, args)
        except Denied as exc:
            return self._deny(ctx, call, str(exc))
        except ValueError as exc:
            return ToolOutcome(f"error: {exc}")
        self._log(ctx, "tool_call", call, {"tool": call.name, "args": _summary(args)})
        return ToolOutcome(content)

    def _finish(self, call: ToolCall, ctx: ToolContext) -> ToolOutcome:
        args, error = _parse_args(call.arguments)
        if error:
            return ToolOutcome(f"error: finish {error}", parse_error=True)
        return ToolOutcome("", is_finish=True, finish_args=args)

    def _deny(self, ctx: ToolContext, call: ToolCall, reason: str) -> ToolOutcome:
        self._log(ctx, "tool_denied", call, {"tool": call.name, "reason": reason})
        return ToolOutcome(f"DENIED: {reason}", denied=True)

    def _log(self, ctx: ToolContext, type: str, call: ToolCall, detail: dict[str, Any]) -> None:
        if ctx.events is not None:
            ctx.events.emit(type, task=ctx.job.task_id, role=ctx.job.role, detail=detail)


def _parse_args(raw: str) -> tuple[dict[str, Any], str | None]:
    try:
        args = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}, "arguments are not valid JSON"
    if not isinstance(args, dict):
        return {}, "arguments must be a JSON object"
    return args, None


def _summary(args: dict[str, Any], limit: int = 120) -> str:
    text = " ".join(json.dumps(args, ensure_ascii=False).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
