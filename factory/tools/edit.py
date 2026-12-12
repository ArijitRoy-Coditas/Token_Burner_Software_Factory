"""edit_file: exact search/replace in an existing file (SPEC §8.4).

``search`` must match exactly once. On 0 or more than 1 matches the file is left
untouched and the tool returns an error; on 0 matches it offers the closest
lines so the model can fix its ``search`` string.
"""

import difflib

from factory.tools.fs import new_project_may_create
from factory.sandbox.paths import Denied, resolve_write
from factory.tools.context import ToolContext

MAX_CANDIDATES = 3


def edit_file(ctx: ToolContext, args: dict[str, object]) -> str:
    if ctx.write_base is None:
        raise Denied("this role cannot write files")
    raw = args.get("path")
    search = args.get("search")
    replace = args.get("replace")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("edit_file needs a 'path'")
    if not isinstance(search, str) or search == "":
        raise ValueError("edit_file needs a non-empty 'search'")
    if not isinstance(replace, str):
        raise ValueError("edit_file 'replace' must be a string")
    target = resolve_write(ctx.write_base, raw, new_project_may_create(ctx))
    if not target.exists():
        return f"error: {raw!r} does not exist; use write_file to create it"
    text = target.read_text(encoding="utf-8", errors="replace")
    count = text.count(search)
    if count == 1:
        start = text[: text.index(search)].count("\n") + 1
        end = start + replace.count("\n")
        target.write_text(text.replace(search, replace, 1), encoding="utf-8")
        where = f"line {start}" if end == start else f"lines {start}-{end}"
        return f"edited {raw} (1 replacement, now {where})"
    if count == 0:
        return f"error: 'search' not found in {raw!r}.{_closest(text, search)}"
    return (
        f"error: 'search' matches {count} times in {raw!r}; it must match exactly once. "
        "Add surrounding lines to make it unique."
    )


def _closest(text: str, search: str) -> str:
    """Up to a few file lines that most resemble the first line of ``search``."""
    needle = search.splitlines()[0] if search.splitlines() else search
    matches = difflib.get_close_matches(needle, text.splitlines(), n=MAX_CANDIDATES, cutoff=0.5)
    if not matches:
        return ""
    joined = "\n".join(f"  {line}" for line in matches)
    return f" Closest lines in the file:\n{joined}"
