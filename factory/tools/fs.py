"""Filesystem tools: list_files, read_file, write_file (SPEC §8.4).

Reads resolve under ``workdir`` and writes under ``write_base`` through the
path policy (§10.1). ``write_file`` creates only: it never overwrites.
"""

from pathlib import Path

from factory.sandbox.paths import Denied, resolve_read, resolve_write
from factory.tools.context import ToolContext

IGNORE_DIRS = frozenset({".git", "node_modules", "target", "dist", "build", ".venv"})
MAX_DEPTH = 3
MAX_LIST_ENTRIES = 400


def _int_arg(args: dict[str, object], name: str, default: int) -> int:
    value = args.get(name, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def list_files(ctx: ToolContext, args: dict[str, object]) -> str:
    """Tree listing under ``path`` (default workdir root), depth ≤ 3; ignores
    ``.git``, ``node_modules``, build output and ``.venv``."""
    raw = str(args.get("path") or ".")
    asked = _int_arg(args, "depth", 2)
    depth = max(1, min(asked, MAX_DEPTH))
    note = f"(depth clamped to {depth})\n" if depth != asked else ""
    root = resolve_read(ctx.workdir, raw)
    if not root.exists():
        return f"{note}path not found: {raw!r}"
    if root.is_file():
        return note + raw
    lines: list[str] = []
    truncated = _walk(root, depth, 0, lines)
    body = "\n".join(lines) if lines else "(empty: no files here yet)"
    if truncated:
        body += f"\n… (listing truncated at {MAX_LIST_ENTRIES} entries)"
    return note + body


def _walk(directory: Path, depth: int, level: int, lines: list[str]) -> bool:
    if level >= depth:
        return False
    try:
        entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError:
        return False
    for entry in entries:
        if len(lines) >= MAX_LIST_ENTRIES:
            return True
        if entry.name == ".git" or (entry.is_dir() and entry.name in IGNORE_DIRS):
            continue  # a worktree's .git is a file; agents never see git either way
        indent = "  " * level
        if entry.is_dir():
            # List a symlinked directory by name but never descend into it: its real
            # target may be outside the workdir (the path policy guards reads of content).
            suffix = "/ -> (symlink)" if entry.is_symlink() else "/"
            lines.append(f"{indent}{entry.name}{suffix}")
            if not entry.is_symlink() and _walk(entry, depth, level + 1, lines):
                return True
        else:
            lines.append(f"{indent}{entry.name}")
    return False


def read_file(ctx: ToolContext, args: dict[str, object]) -> str:
    """Line-numbered text of ``path``; at most ``read_file_max_lines`` lines per call.
    Optional ``start_line`` / ``end_line`` (1-based, inclusive)."""
    raw = args.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("read_file needs a 'path'")
    target = resolve_read(ctx.workdir, raw)
    if not target.exists():
        return f"file not found: {raw!r}"
    if target.is_dir():
        return f"{raw!r} is a directory; use list_files"
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"cannot read {raw!r}: {exc.strerror or exc}"
    lines = text.splitlines()
    asked_start = _int_arg(args, "start_line", 1)
    start = max(1, asked_start)
    note = f"(start_line clamped to {start})\n" if start != asked_start else ""
    end = _int_arg(args, "end_line", start + ctx.read_file_max_lines - 1)
    end = min(end, len(lines), start + ctx.read_file_max_lines - 1)
    if start > len(lines):
        return f"{raw!r} has {len(lines)} lines; start_line {start} is past the end"
    width = len(str(end))
    shown = [f"{i:>{width}}\t{lines[i - 1]}" for i in range(start, end + 1)]
    header = f"{raw} (lines {start}-{end} of {len(lines)})"
    return note + header + "\n" + "\n".join(shown)


def write_file(ctx: ToolContext, args: dict[str, object]) -> str:
    """Create a new file. Fails if it already exists (edit_file changes existing files)."""
    if ctx.write_base is None:
        raise Denied("this role cannot write files")
    raw = args.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("write_file needs a 'path'")
    content = args.get("content", "")
    if not isinstance(content, str):
        raise ValueError("write_file 'content' must be a string")
    target = resolve_write(ctx.write_base, raw, new_project_may_create(ctx))
    if target.exists():
        return f"error: {raw!r} already exists; use edit_file to change it"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {raw} ({len(content)} bytes)"


def new_project_may_create(ctx: ToolContext):  # noqa: ANN201 - Callable[[PurePosixPath, str], bool] | None
    """In a new project (§23.17) the Builder creates the test-runner config itself: a
    config file that did not exist at the task's base commit may be written. One that
    existed stays protected, so a later task can never loosen it (§23.49)."""
    if ctx.commands is None or not ctx.commands.new_project:
        return None
    from factory.sandbox.paths import TEST_CONFIG_REASON

    def allow(rel, reason: str) -> bool:  # noqa: ANN001
        if TEST_CONFIG_REASON not in reason:
            return False
        if not ctx.diff_base:
            return True
        import subprocess

        proc = subprocess.run(["git", "-C", str(ctx.workdir), "cat-file", "-e", f"{ctx.diff_base}:{rel.as_posix()}"],
                              capture_output=True, env=dict(ctx.env) or None)
        return proc.returncode != 0  # not in the base commit: the task creates it

    return allow

