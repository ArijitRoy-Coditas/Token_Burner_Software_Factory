"""Command execution (SPEC §10.2).

Commands are split with ``shlex.split`` and never run through a shell, so
arguments cannot inject shell syntax. Each command runs in its own process
group, which is killed whole on timeout (npm, gradle and friends spawn
children that would otherwise outlive it). The named-command policy for agents
comes in M2.
"""

import os
import shlex
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CommandResult:
    command: str
    exit_code: int | None  # None when the command did not finish or could not start
    output: str  # stdout and stderr interleaved, last ``max_lines`` lines
    timed_out: bool = False
    error: str | None = None  # why it could not start

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def tail(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def _kill_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def execute(
    command: str, cwd: Path, env: Mapping[str, str], timeout: float, max_lines: int = 200
) -> CommandResult:
    """Run ``command`` (never with a shell) and capture its output."""
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return CommandResult(command, None, "", error=f"cannot parse command: {exc}")
    if not argv:
        return CommandResult(command, None, "", error="empty command")
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=dict(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True,
        )
    except FileNotFoundError:
        return CommandResult(command, None, "", error=f"command not found: {argv[0]}")
    except OSError as exc:
        return CommandResult(command, None, "", error=f"cannot start {argv[0]}: {exc.strerror}")
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        output, _ = proc.communicate()
        return CommandResult(command, None, tail(output or "", max_lines), timed_out=True)
    return CommandResult(command, proc.returncode, tail(output or "", max_lines))
