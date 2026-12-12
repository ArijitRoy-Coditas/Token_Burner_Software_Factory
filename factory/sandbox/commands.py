"""Command execution (SPEC §10.2).

Commands are split with ``shlex.split`` and never run through a shell, so
arguments cannot inject shell syntax. Each command runs in its own process
group, which is killed whole on timeout (npm, gradle and friends spawn
children that would otherwise outlive it). The named-command policy for agents
comes in M2.
"""

import os
import re
import shlex
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from shutil import which as _which  # bound at import: tests patch shutil.which
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from factory.models import Commands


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


# --- commands.json policy (SPEC §10.2) ------------------------------------
# Named commands are run with shlex.split (no shell), but a command string is
# still validated at preflight: anything that fetches the network, escalates, or
# pipes into a shell is rejected before any agent can run it.
_DANGEROUS = (
    (re.compile(r"\bcurl\b"), "curl"),
    (re.compile(r"\bwget\b"), "wget"),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r"), "rm -rf"),
    (re.compile(r"\bsudo\b"), "sudo"),
    (re.compile(r"\bssh\b"), "ssh"),
    (re.compile(r"\bscp\b"), "scp"),
    (re.compile(r"\bgit\s+push\b"), "git push"),
    (re.compile(r"\|\s*sh\b"), "|sh"),
    (re.compile(r"\|\s*bash\b"), "| bash"),
)


def dangerous_reason(command: str) -> str | None:
    """Why ``command`` is rejected for commands.json, or None if it is allowed."""
    for pattern, label in _DANGEROUS:
        if pattern.search(command):
            return f"contains {label!r}, which is not allowed in commands.json"
    return None


def validate_commands(commands: "Commands") -> list[str]:
    """Reject dangerous command strings in a commands.json (§10.2). Returns errors."""
    named = (
        ("build", commands.build), ("test", commands.test),
        ("test_single", commands.test_single), ("lint", commands.lint), ("start", commands.start),
    )
    errors: list[str] = []
    for field, value in named:
        if value and (reason := dangerous_reason(value)):
            errors.append(f"commands.json {field}: {reason}")
    for i, cmd in enumerate(commands.install):
        if reason := dangerous_reason(cmd):
            errors.append(f"commands.json install[{i}]: {reason}")
    return errors


def _kill_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _windows_exe(name: str, cwd: Path, env: Mapping[str, str]) -> str:
    if "/" in name or "\\" in name:
        return _which(str(Path(cwd) / name)) or name
    return _which(name, path=env.get("PATH") or env.get("Path")) or name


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
    if os.name == "nt":  # Windows looks argv[0] up in the parent's PATH and cwd, not env's / cwd=
        argv[0] = _windows_exe(argv[0], cwd, env)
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
