"""Tool calls as plain text, for models without native tool calling (SPEC §8.2 json mode).

The agent history always stays in the OpenAI shape (assistant ``tool_calls``, ``tool``
results). For a json-mode model, ``to_text_messages`` rewrites it on the way out: the
tools are described in the system prompt, earlier calls become fenced JSON, results
become user turns. ``parse_tool_call`` reads the reply back into a tool call. It also
rescues native-mode replies whose server returned the call as text in ``content``.

Open-weight models are trained on their own tool names (Llama's ``json``, gpt-oss's
``functions.x`` / ``repo_browser.open_file``) and call those under pressure.
``resolve_tool_name`` maps such a name to the similar tool the role was given, never
to one it was not. ``salvage_tool_call`` reads a call the provider rejected only for
its name (Groq ``failed_generation``) back as the aliased call.

``strip_think`` removes ``<think>…</think>`` blocks that reasoning models put in
``content`` when the server has no reasoning parser.
"""

import json
import re
from typing import Any

Message = dict[str, Any]

_THINK_RE = re.compile(r"<(think|thinking)>.*?</\1>\s*", re.S | re.I)
_OPEN_THINK_RE = re.compile(r"^\s*<(think|thinking)>", re.I)
_FENCE_RE = re.compile(r"```(?:json|tool_call|tool)?\s*\n?(.*?)```", re.S | re.I)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

_FUNCTION_TAG_RE = re.compile(r"<function=([\w.\-]+)>?(.*?)</function>", re.S)  # Llama on Groq
# shortcut: names seen from Llama / gpt-oss / Qwen; add one here when a run fails on a new name.
_ALIASES = {
    "finish": ("json", "final", "final_answer", "answer", "respond", "response", "output", "submit",
               "result", "return", "done", "complete"),
    "read_file": ("open_file", "open", "read", "cat", "view_file", "get_file"),
    "list_files": ("ls", "list", "list_dir", "list_directory", "tree", "print_tree"),
    "search": ("grep", "rg", "find", "search_files", "search_code", "code_search"),
    "write_file": ("write", "create_file", "save_file"),
    "edit_file": ("edit", "replace", "str_replace", "replace_in_file"),
}
_ALIAS_OF = {alias: tool for tool, aliases in _ALIASES.items() for alias in aliases}

FORMAT = '```json\n{"tool": "<tool name>", "args": {<arguments>}}\n```'


def strip_think(text: str | None) -> str | None:
    """``text`` without reasoning blocks; a block never closed (cut off) leaves ""."""
    if not text:
        return text
    cleaned = _THINK_RE.sub("", text)
    if _OPEN_THINK_RE.match(cleaned):
        return ""
    return cleaned


def tools_prompt(tools: list[dict[str, Any]]) -> str:
    lines = [
        "To use a tool, reply with exactly one JSON object and nothing else, in this form:",
        FORMAT,
        "One tool call per reply. You get its result in the next message. Tools:",
    ]
    for tool in tools:
        function = tool.get("function") or {}
        params = json.dumps(function.get("parameters") or {}, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"- {function.get('name')}: {function.get('description', '')}\n  args: {params}")
    return "\n".join(lines)


def to_text_messages(messages: list[Message], tools: list[dict[str, Any]] | None) -> list[Message]:
    """The history as plain user/assistant/system text. Consecutive turns of the same
    role are merged: some chat templates require strict user/assistant alternation."""
    names = {c.get("id"): (c.get("function") or {}).get("name", "tool")
             for m in messages for c in m.get("tool_calls") or []}
    out: list[Message] = []
    if tools and not (messages and messages[0].get("role") == "system"):
        out.append({"role": "system", "content": tools_prompt(tools)})
    for m in messages:
        role, content = m.get("role"), m.get("content") or ""
        if role == "system" and tools:
            content = f"{content}\n\n{tools_prompt(tools)}"
        elif role == "assistant" and m.get("tool_calls"):
            content = "\n".join(_as_text(c) for c in m["tool_calls"])
        elif role == "tool":
            role, content = "user", f"Result of {names.get(m.get('tool_call_id'), 'tool')}:\n{content}"
        if out and out[-1]["role"] == role and role != "system":
            out[-1] = {"role": role, "content": f"{out[-1]['content']}\n\n{content}"}
        else:
            out.append({"role": role, "content": content})
    return out


def _as_text(call: dict[str, Any]) -> str:
    function = call.get("function") or {}
    try:
        args = json.loads(function.get("arguments") or "{}")
    except (ValueError, TypeError):
        args = function.get("arguments")
    body = json.dumps({"tool": function.get("name"), "args": args}, ensure_ascii=False)
    return f"```json\n{body}\n```"


def resolve_tool_name(name: str, names: set[str]) -> str | None:
    """``name`` if offered, else the offered tool it stands for (namespace dropped, case
    ignored, ``_ALIASES``); None if nothing offered matches."""
    if name in names:
        return name
    base = name.rsplit(".", 1)[-1].strip().lower()
    if base in names:
        return base
    target = _ALIAS_OF.get(base)
    return target if target in names else None


def parse_tool_call(text: str | None, names: set[str]) -> tuple[dict[str, Any] | None, str | None]:
    """(OpenAI-shaped tool call, None), or (None, a message telling the model what to fix).
    Accepts ``{"tool"|"name": …, "args"|"arguments"|"parameters": {…}}`` in a code fence
    or bare, with trailing commas, and ``<function=name>{…}</function>``. Names go
    through ``resolve_tool_name``."""
    unknown: str | None = None
    for raw_name, args in _candidates(text or ""):
        name = resolve_tool_name(raw_name, names)
        if name is None:
            unknown = raw_name
            continue
        if not isinstance(args, dict):
            return None, f"The args of {name!r} must be a JSON object. Reply with:\n{FORMAT}"
        return _call(name, args), None
    if unknown is not None:
        return None, f"There is no tool {unknown!r}. Tools: {', '.join(sorted(names))}. Reply with:\n{FORMAT}"
    return None, f"Your reply had no tool call. Reply with exactly one JSON object:\n{FORMAT}"


def salvage_tool_call(text: str | None, names: set[str]) -> dict[str, Any] | None:
    """The call in a provider-rejected generation, only when its name was not offered
    but resolves to one that was (so the rejection was about the name, not the args)."""
    for raw_name, args in _candidates(text or ""):
        name = resolve_tool_name(raw_name, names)
        if name is not None and raw_name not in names and isinstance(args, dict):
            return _call(name, args)
    return None


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": "call_text_1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def _candidates(text: str):
    """(name, args) pairs: ``<function=…>`` tags, then JSON objects with a name."""
    for match in _FUNCTION_TAG_RE.finditer(text):
        yield match.group(1), _loads_args(match.group(2).strip() or "{}")
    for obj in _json_objects(text):
        name = obj.get("tool", obj.get("name"))
        if isinstance(name, str):
            yield name, _loads_args(next((obj[k] for k in ("args", "arguments", "parameters") if k in obj), {}))


def _loads_args(args: Any) -> Any:
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return args
    return args


def _json_objects(text: str):
    """Dicts found in ``text``: fenced blocks first, then each balanced ``{…}``."""
    chunks = [m.group(1) for m in _FENCE_RE.finditer(text)] + list(_balanced(text))
    for chunk in chunks:
        for candidate in (chunk, _TRAILING_COMMA_RE.sub(r"\1", chunk)):
            try:
                obj = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj
                break


def _balanced(text: str):
    """Each top-level ``{…}`` span, skipping braces inside JSON strings."""
    depth, start, in_string, escaped = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"' and depth:
            in_string = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0:
                yield text[start:i + 1]
