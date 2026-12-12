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
from pathlib import Path
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from factory.llm.client import ToolCall
from factory.sandbox.paths import Denied
from factory.tools import diff as diff_tool
from factory.tools import edit as edit_tool
from factory.tools import fs
from factory.tools import qa as qa_tool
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
    "tester_compact": (),  # opt-in compact Tester: finish only (§23.26)
    "planner": ("list_files", "read_file", "search"),
    "builder": (
        "list_files", "read_file", "search", "write_file", "edit_file",
        "run", "diff", "request_dependency",
    ),
    "reviewer": ("list_files", "read_file", "search", "diff"),
    "fixer": ("list_files", "read_file", "search"),
    # §23.30: black-box only. No file tools: the QA agent never reads the source.
    "qa": ("start_app", "restart_app", "http_request", "call_function", "run_command"),
    "ba": (),  # §11.9: rules on disputed bugs from the ticket, finish only
    "qa_review": (),  # §11.9: QA's answer to "not a bug", finish only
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
    folder = args.get("folder")
    folder = folder.strip().strip("/") if isinstance(folder, str) and folder.strip().strip("/.") else None
    if ctx.dependency_handler is None:
        raise Denied("dependency installation is not available in this run")
    if folder:  # a sub-package (server/, client/ …), §23.48
        return ctx.dependency_handler(name, version, reason, folder=folder)  # type: ignore[call-arg]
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
    **qa_tool.HANDLERS,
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
        "description": "Show git diff of the worktree against the task's base commit (test reports such "
                       "as junit.xml are left out). Give path to see one file's diff.",
        "parameters": {"type": "object", "properties": {"path": _STR}},
    },
    "request_dependency": {
        "description": "Ask the orchestrator to install a dependency; it is checked and installed.",
        "parameters": {
            "type": "object",
            "properties": {"name": _STR, "version": _STR, "reason": _STR,
                           "folder": {"type": "string", "description": "the folder whose package.json gets it, "
                                      "e.g. server or client, when the repo has several; omit for the repo root"}},
            "required": ["name", "reason"],
        },
    },
    **qa_tool.SCHEMAS,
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


def without_required(schema: Any) -> Any:
    """A copy of ``schema`` with no ``required`` lists; each required property says
    "required" in its description instead. Used for ``finish`` only: the provider
    must not reject a finish call for a missing field (Groq does, before our code
    sees it), because our pydantic check tells the model exactly what is missing.
    Tool schemas keep ``required`` (handlers expect their arguments)."""
    if isinstance(schema, list):
        return [without_required(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "required" and isinstance(value, list):
            continue
        if key in ("properties", "$defs", "definitions", "patternProperties") and isinstance(value, dict):
            out[key] = {k: without_required(v) for k, v in value.items()}
        else:
            out[key] = without_required(value)
    required = schema.get("required")
    properties = out.get("properties")
    if isinstance(required, list) and isinstance(properties, dict):
        for name in required:
            prop = properties.get(name)
            if isinstance(prop, dict):
                properties[name] = {**prop, "description": f"{prop['description']} (required)"
                                    if prop.get("description") else "required"}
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


def _inline_finish_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline only this Pydantic schema's local definitions, with expansion bounds."""
    definitions = schema.get("$defs", {})
    remaining = 8192

    def expand(node: Any, stack: tuple[str, ...] = (), depth: int = 0) -> Any:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 48:
            raise ValueError("finish schema expansion limit exceeded")
        if isinstance(node, list):
            return [expand(item, stack, depth + 1) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"]
            prefix = "#/$defs/"
            if not isinstance(ref, str) or not ref.startswith(prefix):
                raise ValueError("finish schema references must stay in local definitions")
            key = ref[len(prefix):].replace("~1", "/").replace("~0", "~")
            if key in stack or not isinstance(definitions.get(key), dict):
                raise ValueError(f"recursive or unresolved local finish schema definition: {key}")
            resolved = expand(definitions[key], (*stack, key), depth + 1)
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            return {**resolved, **expand(siblings, stack, depth + 1)}
        return {k: expand(v, stack, depth + 1) for k, v in node.items() if k != "$defs"}

    return expand(schema)


def finish_schema(output_model: type[BaseModel] | None, *,
                  structured: bool = False) -> dict[str, Any]:
    """The ``finish`` tool: its arguments are the role's output model (§8.2)."""
    if output_model is None:
        parameters: dict[str, Any] = {"type": "object", "properties": {}}
    else:
        relaxed = relax_schema(output_model.model_json_schema())
        parameters = _inline_finish_defs(relaxed) if structured else without_required(relaxed)
    return {
        "type": "function",
        "function": {
            "name": FINISH,
            "description": "Finish the job. Arguments must match the role's output schema; "
                           "fields marked required must be present.",
            "parameters": parameters,
        },
    }


def tool_schemas(tool_names: list[str], output_model: type[BaseModel] | None, *,
                 structured_finish: bool = False) -> list[dict[str, Any]]:
    """OpenAI tool definitions for a job's tools, with ``finish`` last."""
    schemas = [_tool_schema(name) for name in tool_names if name in _SCHEMAS]
    schemas.append(finish_schema(output_model, structured=structured_finish))
    return schemas


# --- foreign tool names (gpt-oss) -------------------------------------------

# gpt-oss was trained with a "repo_browser" tool set and sometimes calls those
# names (or ours behind a "functions." prefix). Map them onto our tools; the
# result tells the model the real name (§23.15). (target tool, argument renames)
TOOL_ALIASES: dict[str, tuple[str, dict[str, str]]] = {
    "run_test": ("run", {"test": "name"}),
    "run_tests": ("run", {"test": "name"}),
    "repo_browser.list_files": ("list_files", {}),
    "repo_browser.print_tree": ("list_files", {}),
    "repo_browser.open_file": ("read_file", {"line_start": "start_line", "line_end": "end_line"}),
    "repo_browser.read_file": ("read_file", {"line_start": "start_line", "line_end": "end_line"}),
    "repo_browser.search": ("search", {"query": "pattern"}),
    "repo_browser.write_file": ("write_file", {}),
}
_ALIAS_PREFIXES = ("functions.", "repo_browser.", "tools.")


def resolve_alias(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(our tool name, arguments with our names) for a known foreign name, else None."""
    if name in TOOL_ALIASES:
        target, renames = TOOL_ALIASES[name]
    else:
        rest = next((name[len(p):] for p in _ALIAS_PREFIXES if name.startswith(p)), None)
        if rest is None or (rest not in HANDLERS and rest != FINISH):
            return None
        target, renames = rest, {}
    out = {renames.get(k, k): v for k, v in args.items()}
    if target == "run" and not out.get("name"):
        out["name"] = "test"  # run_test / run_tests with no name: the test suite
    return target, out


# --- dispatch -------------------------------------------------------------


# Appended to a denial in a finish-only job: the denial is about the tool, not the
# file, and a model must not conclude a file is missing from it (§23.27).
FINISH_ONLY_DENIAL = (
    " in this job. This job has no repository tools: everything you need, including any "
    "change under review, is already in your prompt. A denied call does not mean a file is "
    "missing. Call finish."
)


# Appended to a QA agent's denied call (§23.33): it tests as a user, so point it at
# the tools it does have instead of letting it retry file reads until the job ends.
QA_DENIAL = (
    ". You test as a user and never read code. Start the app with start_app (the ticket's start command, "
    "with {port} and {data_dir}), then use http_request; for a library, use call_function on a module from "
    "project_files; for a command-line program, use run_command (python -m <module> …)."
)


def _manifest_note(ctx: ToolContext, raw: str) -> str:
    """Registry check of a package.json the agent just wrote (§23.49). Never raises."""
    try:
        from factory.tools.manifest_check import check_package_json

        base = Path(ctx.write_base or ctx.workdir)
        return check_package_json(base / raw, base, ctx.env)
    except Exception:  # noqa: BLE001
        return ""


SHELL_PROGRAMS = frozenset({"ls", "cat", "head", "tail", "wc", "nl", "less", "more", "find", "grep", "rg",
                            "tree", "dir", "egrep", "pwd"})

_PATH_TOOLS = frozenset({"read_file", "write_file", "edit_file", "list_files", "search"})


def _our_arg_names(name: str, args: dict[str, Any], workdir: Path) -> dict[str, Any]:
    """Our own tools called with another harness's argument names (file_path,
    old_string …) or an absolute /workspace/ path: map them (§23.49)."""
    if name not in _PATH_TOOLS:
        return args
    from factory.tools import foreign

    mapped = foreign.translate(name, args, workdir)
    if not isinstance(mapped, tuple) or mapped[0] != name:
        return args
    merged = {**args, **{k: v for k, v in mapped[1].items() if v is not None and v != ""}}
    for key in ("file_path", "absolute_path", "filename", "old_string", "new_string", "offset", "limit"):
        merged.pop(key, None)
    if isinstance(merged.get("path"), str):
        merged["path"] = foreign.relative_path(merged["path"], workdir)
    return merged


class Registry:
    """Dispatches tool calls for one engine, enforcing the §8.4 matrix."""

    def execute(self, call: ToolCall, ctx: ToolContext) -> ToolOutcome:
        if call.name == "run":  # run {"command": "ls -la"}: a shell habit, not a command name (§23.49)
            args, error = _parse_args(call.arguments)
            name = args.get("name") if not error else None
            if name in ("mkdir", "md") and ctx.write_base is not None:  # needs no run permission: like write_file
                from factory.tools.run import make_folders
                try:
                    return ToolOutcome(make_folders(ctx, args.get("arg") or args.get("path") or ""))
                except Denied as exc:
                    return self._deny(ctx, call, str(exc))
                except ValueError as exc:
                    return ToolOutcome(f"error: {exc}")
            if isinstance(name, str) and name in HANDLERS and name != "run":  # run {"name": "diff"}
                return self.execute(ToolCall(call.id, name, json.dumps(
                    {k: v for k, v in args.items() if k not in ("name", "arg")})), ctx)
            if not error and isinstance(name, str) and name in ("run", "shell", "bash", "command", "exec") \
                    and isinstance(args.get("arg"), str):
                args = {"command": args["arg"]}
            elif not error and isinstance(name, str) and name in SHELL_PROGRAMS:
                # run {"name": "head", "arg": "src/x.ts"}: a shell program as a command name
                args = {"command": f"{name} {args.get('arg') or args.get('path') or ''}".strip()}
            if not error and isinstance(args.get("command"), str) and not args.get("name"):
                foreign_call = ToolCall(call.id, "run_shell_command", call.arguments)
                return self._foreign(foreign_call, args, ctx) or self._deny(ctx, call, "run needs a command 'name'")
        if call.name != FINISH and call.name not in HANDLERS:
            aliased = self._aliased(call, ctx)
            if aliased is not None:
                return aliased
        role = ctx.job.role
        allowed = set(ctx.job.tools) & (set(ROLE_TOOLS.get(role, ())) | {FINISH})
        if call.name == FINISH:
            return self._finish(call, ctx)
        if call.name not in allowed:
            reason = f"tool {call.name!r} is not available to role {role!r}"
            if set(ctx.job.tools) <= {FINISH}:
                reason += FINISH_ONLY_DENIAL
            elif role == "qa":
                reason += QA_DENIAL
            elif call.name == "run":
                reason += (". Nothing can be run yet (no test or build command is set; in a new project the "
                           "factory installs dependencies and works out the commands after you finish). Write the "
                           "code and its tests, then call finish: the gate runs everything. Do not call run again")
            return self._deny(ctx, call, reason)
        if call.name not in HANDLERS:
            return self._deny(ctx, call, f"unknown tool {call.name!r}")
        args, error = _parse_args(call.arguments)
        if error:
            return ToolOutcome(f"error: {error}", parse_error=True)
        args = _our_arg_names(call.name, args, Path(ctx.workdir))
        try:
            content = HANDLERS[call.name](ctx, args)
        except Denied as exc:
            return self._deny(ctx, call, str(exc))
        except ValueError as exc:
            return ToolOutcome(f"error: {exc}")
        self._log(ctx, "tool_call", call, {"tool": call.name, "args": _summary(args)})
        if call.name in WRITE_TOOLS and ctx.after_write is not None:
            _after_write(ctx, call.name, args)
        if call.name in ("write_file", "edit_file") and str(args.get("path", "")).endswith("package.json") \
                and not content.startswith("error"):
            content += _manifest_note(ctx, str(args["path"]))
        return ToolOutcome(content)

    def _aliased(self, call: ToolCall, ctx: ToolContext) -> ToolOutcome | None:
        """Run a foreign-named call as our tool, with a note naming the real tool."""
        args, error = _parse_args(call.arguments)
        alias = None if error else resolve_alias(call.name, args)
        if alias is None and not error:
            return self._foreign(call, args, ctx)
        if alias is None:
            return None
        target, renamed = alias
        outcome = self.execute(ToolCall(call.id, target, json.dumps(renamed, ensure_ascii=False)), ctx)
        if outcome.is_finish:
            return outcome
        note = f"(there is no tool {call.name!r}; this ran as {target!r}. Call {target!r} next time.)\n"
        return ToolOutcome(note + outcome.content, denied=outcome.denied, parse_error=outcome.parse_error)

    def _foreign(self, call: ToolCall, args: dict[str, Any], ctx: ToolContext) -> ToolOutcome | None:
        """Other harnesses' tool names (glob, run_shell_command, …) as ours (§23.49)."""
        from factory.sandbox.paths import resolve_read
        from factory.tools import foreign

        allowed = set(ctx.job.tools) & set(ROLE_TOOLS.get(ctx.job.role, ()))
        commands = ctx.commands
        named = ({"test": commands.test, "build": commands.build, "lint": commands.lint, "setup": commands.setup}
                 if commands is not None and "run" in allowed else {})
        result = foreign.translate(call.name, args, Path(ctx.workdir), named)
        if result is None:
            return None
        if isinstance(result, str):
            return self._deny(ctx, call, result)
        target, renamed = result
        if target == "glob":
            if "list_files" not in allowed:
                return self._deny(ctx, call, f"tool {call.name!r} is not available to role {ctx.job.role!r}")
            try:
                base = resolve_read(Path(ctx.workdir), str(renamed.get("path") or "."))
                content = foreign.glob_files(Path(ctx.workdir), base, str(renamed.get("pattern") or "*"))
            except Denied as exc:
                return self._deny(ctx, call, str(exc))
            except (ValueError, OSError) as exc:
                return ToolOutcome(f"error: {exc}")
            self._log(ctx, "tool_call", call, {"tool": "glob", "args": _summary(renamed)})
            return ToolOutcome(content)
        outcome = self.execute(ToolCall(call.id, target, json.dumps(renamed, ensure_ascii=False)), ctx)
        if outcome.is_finish:
            return outcome
        note = f"(there is no tool {call.name!r}; this ran as {target!r} {json.dumps(renamed)[:200]}. " \
               f"Call {target!r} next time.)\n"
        return ToolOutcome(note + outcome.content, denied=outcome.denied, parse_error=outcome.parse_error)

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


# Tools that may change files: the checkpoint hook runs after each (§23.16).
WRITE_TOOLS = frozenset({"write_file", "edit_file", "request_dependency"})


def _after_write(ctx: ToolContext, tool: str, args: dict[str, Any]) -> None:
    """Run the checkpoint hook. A failing hook never fails the tool call: the
    write already happened and the end-of-run checkpoint commits it anyway."""
    target = args.get("path") if tool != "request_dependency" else args.get("name")
    note = f"{tool} {target}" if isinstance(target, str) and target else tool
    try:
        ctx.after_write(note)  # type: ignore[misc]
    except Exception as exc:  # noqa: BLE001 - a checkpoint problem must not end the job
        if ctx.events is not None:
            ctx.events.emit("error", task=ctx.job.task_id, role=ctx.job.role,
                            detail={"reason": "checkpoint failed", "error": str(exc)[-500:]})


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
