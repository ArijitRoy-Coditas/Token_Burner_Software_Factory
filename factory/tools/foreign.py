"""Tool names other coding harnesses taught the model, run as ours (§23.49).

Models like Qwen Coder were trained with tools such as ``run_shell_command``,
``glob``, ``list_directory``, ``search_file_content`` and ``replace``. A denial
costs a step, and the same denied call repeated ends the job (live run
20261212-120435: T1 failed twice that way). So their read-only intents are
translated to our tools, which keep every permission and path check:

- ``glob`` / ``find_files``: a real, read-only file glob (``**``, ``{a,b}``).
- ``run_shell_command`` (and ``bash``, ``shell``, ``run_terminal_cmd``,
  ``execute_command``): only reading commands are translated: ``cat``/``head``/
  ``tail``/``wc``/``nl`` → ``read_file``, ``ls``/``tree`` → ``list_files``,
  ``find -name`` → glob, ``grep``/``rg`` → ``search``; a command equal to a
  configured named command (``npm test``) → ``run``. Anything else is refused with
  what to use instead. Never a shell: no arbitrary command ever runs.
- Argument names are mapped (``file_path`` → ``path``, ``old_string``/``new_string``
  → ``search``/``replace``, ``offset``/``limit`` → line range), and absolute
  paths such as ``/workspace/src/x.ts`` become repo-relative when that file exists.
"""

import fnmatch
import re
import shlex
from pathlib import Path
from typing import Any

from factory.sandbox.paths import is_secret_file

SHELL_NAMES = frozenset({"run_shell_command", "bash", "shell", "run_terminal_cmd", "execute_command",
                         "terminal", "exec", "run_bash"})
GLOB_NAMES = frozenset({"glob", "find_files", "file_search"})
_PATH_KEYS = ("path", "file_path", "absolute_path", "filename", "file", "dir_path", "directory", "target_file")
_ROOT_PREFIXES = ("/workspace/", "/repo/", "/app/", "/project/", "/code/", "/src/../", "./")
_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".factory", "dist", "build", "coverage"}
GLOB_MAX = 200
NO_SHELL = ("There is no shell. Use read_file to look at a file, list_files or glob to find files, search to "
            "find text{run}; write_file creates missing folders itself. The factory builds and tests your work at the gate after you call finish; do not "
            "repeat this call.")


def relative_path(raw: Any, workdir: Path) -> Any:
    """``/workspace/src/x.ts`` → ``src/x.ts`` (and the workdir's own absolute path)."""
    if not isinstance(raw, str) or not raw:
        return raw
    text = raw.strip()
    root = str(workdir).rstrip("/") + "/"
    if text.startswith(root):
        return text[len(root):] or "."
    for prefix in _ROOT_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix):] or "."
    if text.startswith("/"):  # stays inside the repo: /etc/x becomes a missing etc/x there
        return text.lstrip("/") or "."
    return text


def _path_arg(args: dict[str, Any], workdir: Path) -> str | None:
    for key in _PATH_KEYS:
        if isinstance(args.get(key), str) and args[key].strip():
            return relative_path(args[key], workdir)
    return None


def translate(name: str, args: dict[str, Any], workdir: Path,
              named: dict[str, str | None] | None = None) -> tuple[str, dict[str, Any]] | str | None:
    """(our tool, our arguments), or a refusal text, or None for an unknown name."""
    if name in GLOB_NAMES:
        return "glob", {"pattern": str(args.get("pattern") or args.get("glob") or args.get("query") or "*"),
                        "path": _path_arg(args, workdir) or "."}
    if name in SHELL_NAMES:
        return _shell(str(args.get("command") or args.get("cmd") or ""), workdir, named or {})
    path = _path_arg(args, workdir)
    if name in ("read_file", "read", "view_file", "open_file", "cat"):
        out: dict[str, Any] = {"path": path}
        if isinstance(args.get("offset"), int):
            out["start_line"] = args["offset"] + 1
            if isinstance(args.get("limit"), int):
                out["end_line"] = args["offset"] + args["limit"]
        for key in ("start_line", "end_line"):
            if key in args:
                out[key] = args[key]
        return "read_file", out
    if name in ("write_file", "create_file", "write"):
        return "write_file", {"path": path, "content": args.get("content", args.get("text", ""))}
    if name in ("replace", "edit", "str_replace", "edit_file", "str_replace_editor", "apply_edit"):
        return "edit_file", {"path": path,
                             "search": args.get("search", args.get("old_string", args.get("old_str", ""))),
                             "replace": args.get("replace", args.get("new_string", args.get("new_str", "")))}
    if name in ("list_directory", "ls", "list_dir", "list_files"):
        return "list_files", {"path": path or "."}
    if name in ("search_file_content", "grep", "grep_search", "search", "ripgrep", "codebase_search"):
        out = {"pattern": str(args.get("pattern") or args.get("query") or args.get("regex") or "")}
        if path:
            out["path"] = path
        if args.get("include") or args.get("glob"):
            out["glob"] = str(args.get("include") or args.get("glob"))
        return "search", out
    if name == "read_many_files":
        return ("read_many_files is not available: call read_file once per file "
                "(paths relative to the repository root).")
    return None


def _shell(command: str, workdir: Path, named: dict[str, str | None]) -> tuple[str, dict[str, Any]] | str:
    runnable = [k for k, v in named.items() if v]
    refusal = NO_SHELL.format(run=(", and run with name " + "/".join(sorted(runnable)) + " to run checks")
                              if runnable else "")
    text = command.strip()
    for name, configured in named.items():
        if configured and text == configured.strip():
            return "run", {"name": name}
    mk = re.fullmatch(r"\s*mkdir\s+((?:-p\s+)?[\w./ -]+)\s*", text)
    if mk:  # only a plain "mkdir [-p] dirs": created under the write path policy
        return "run", {"name": "mkdir", "arg": " ".join(relative_path(d, workdir) for d in mk.group(1).split()
                                                     if d != "-p")}
    if re.search(r"[<>]|\btee\b|\b(?:rm|mv|cp|chmod|mkdir|touch|sed\s+-i|npm|npx|pnpm|yarn|node|python3?|tsc)\b",
                 text):
        return refusal  # writes, deletes and programs: never translated
    text = re.sub(r"^\s*cd\s+[^;&|]+(?:&&|;)\s*", "", text)  # a leading "cd <dir> &&"
    first = re.split(r"&&|\|\||;|\|", text)[0].strip()
    try:
        argv = shlex.split(first)
    except ValueError:
        return refusal
    if not argv:
        return refusal
    tool, rest = Path(argv[0]).name, argv[1:]
    files = [a for a in rest if not a.startswith("-") and not a.isdigit()]
    if tool in ("cat", "head", "tail", "wc", "nl", "less", "more", "bat") and files:
        out: dict[str, Any] = {"path": relative_path(files[0], workdir)}
        lines = _number_after(rest, "-n")
        if tool == "head" and lines:
            out.update(start_line=1, end_line=lines)
        return "read_file", out
    if tool == "pwd":
        return "list_files", {"path": "."}
    if tool in ("ls", "tree", "dir"):
        return "list_files", {"path": relative_path(files[0], workdir) if files else "."}
    if tool == "find":
        name = _value_after(rest, ("-name", "-iname", "-path"))
        base = relative_path(files[0], workdir) if files and not files[0].startswith("*") else "."
        return "glob", {"pattern": f"**/{name}" if name else "**/*", "path": base}
    if tool in ("grep", "rg", "egrep", "ag") and files:
        pattern, where = files[0], files[1] if len(files) > 1 else None
        out = {"pattern": pattern}
        if where:
            out["path"] = relative_path(where, workdir)
        return "search", out
    return refusal


def _number_after(args: list[str], flag: str) -> int | None:
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args) and args[i + 1].isdigit():
            return int(args[i + 1])
        if re.fullmatch(r"-\d+", a):
            return int(a[1:])
    return None


def _value_after(args: list[str], flags: tuple[str, ...]) -> str | None:
    for i, a in enumerate(args):
        if a in flags and i + 1 < len(args):
            return args[i + 1].strip("'\"").split("/")[-1]
    return None


def _expand_braces(pattern: str) -> list[str]:
    match = re.search(r"\{([^{}]*)\}", pattern)
    if not match:
        return [pattern]
    out: list[str] = []
    for option in match.group(1).split(","):
        out += _expand_braces(pattern[:match.start()] + option + pattern[match.end():])
    return out[:64]


def glob_files(workdir: Path, base: Path, pattern: str) -> str:
    """Files under ``base`` matching ``pattern`` (``**`` and ``{a,b}``), repo-relative,
    never in .git / node_modules / build output, never a secret file."""
    patterns = _expand_braces(pattern.strip().lstrip("./") or "*")
    found: list[str] = []
    for path in sorted(base.rglob("*")):
        rel_parts = path.relative_to(workdir).parts
        if not path.is_file() or any(p in _SKIP_DIRS for p in rel_parts) or is_secret_file(path.name):
            continue
        rel_base = path.relative_to(base).as_posix()
        if any(fnmatch.fnmatch(rel_base, p) or ("/" not in p and fnmatch.fnmatch(path.name, p))
               or (p.startswith("**/") and fnmatch.fnmatch(rel_base, p[3:])) for p in patterns):
            found.append(path.relative_to(workdir).as_posix())
            if len(found) >= GLOB_MAX:
                break
    if not found:
        return f"no files match {pattern!r}"
    more = f"\n(first {GLOB_MAX} shown)" if len(found) >= GLOB_MAX else ""
    return "\n".join(found) + more
