"""diff: ``git diff <task base>..HEAD`` of the worktree (SPEC §8.4).

This is factory code running git, not the agent: the agent only sees the output.
Work is committed before review (§12), so the diff is the task's committed change.
"""

import subprocess

from factory.tools.context import ToolContext

GIT_TIMEOUT_S = 60.0
MAX_DIFF_LINES = 4000


# §23.55 Files the test run writes (jest-junit's junit.xml, coverage reports) are
# committed with the task but are not the change: in a live run junit.xml filled the
# whole truncated diff and the reviewer never saw the source.
GENERATED_EXCLUDES = (
    ":(exclude,glob)**/junit.xml", ":(exclude,glob)**/coverage/**", ":(exclude,glob)**/*.lcov",
)
_GIT_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color")


def _path_arg(raw: object) -> str | None:
    """A repo-relative path to limit the diff to, or None for the whole change."""
    if raw is None or raw == "":
        return None
    path = str(raw).strip().removeprefix("./")
    if path.startswith(("-", "/", ":")) or ".." in path.split("/") or "\x00" in path:
        raise ValueError(f"path {raw!r} is not a file of this repository")
    return path


def diff(ctx: ToolContext, args: dict[str, object]) -> str:
    base = ctx.diff_base
    try:
        path = _path_arg(args.get("path"))
    except ValueError as exc:
        return f"error: {exc}"
    argv = ["git", "-C", str(ctx.workdir), *_GIT_DIFF, f"{base}..HEAD" if base else "HEAD", "--"]
    argv += [path] if path else [".", *GENERATED_EXCLUDES]
    try:
        proc = subprocess.run(
            argv, env=dict(ctx.env), capture_output=True, text=True,
            timeout=GIT_TIMEOUT_S, errors="replace",
        )
    except FileNotFoundError:
        return "error: git is not installed"
    except subprocess.TimeoutExpired:
        return "error: git diff timed out"
    if proc.returncode != 0:
        return f"error: git diff failed: {' '.join(proc.stderr.split())[:200]}"
    if not proc.stdout.strip():
        return f"(no changes to {path})" if path else "(no changes)"
    lines = proc.stdout.splitlines()
    if len(lines) > MAX_DIFF_LINES:
        return "\n".join(lines[:MAX_DIFF_LINES]) + f"\n… (diff truncated at {MAX_DIFF_LINES} lines)"
    return proc.stdout
