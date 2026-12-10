"""diff: ``git diff <task base>..HEAD`` of the worktree (SPEC §8.4).

This is factory code running git, not the agent: the agent only sees the output.
Work is committed before review (§12), so the diff is the task's committed change.
"""

import subprocess

from factory.tools.context import ToolContext

GIT_TIMEOUT_S = 60.0
MAX_DIFF_LINES = 4000


def diff(ctx: ToolContext, args: dict[str, object]) -> str:
    base = ctx.diff_base
    argv = ["git", "-C", str(ctx.workdir), "diff"]
    argv.append(f"{base}..HEAD" if base else "HEAD")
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
        return "(no changes)"
    lines = proc.stdout.splitlines()
    if len(lines) > MAX_DIFF_LINES:
        return "\n".join(lines[:MAX_DIFF_LINES]) + f"\n… (diff truncated at {MAX_DIFF_LINES} lines)"
    return proc.stdout
