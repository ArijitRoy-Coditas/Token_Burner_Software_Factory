"""run: execute a named command from commands.json (SPEC §8.4, §10.2).

Agents never run arbitrary shell. ``run`` takes a command **name** (``build``,
``lint``, ``test_single``, or the task's ``check``); the string comes from
``commands.json`` and is executed with ``shlex.split`` and no shell. A
``test_single`` ``arg`` must match the §10.2 pattern and its file part must pass
the read path policy.
"""

import re

from factory.models import Commands
from factory.sandbox.commands import execute
from factory.sandbox.paths import Denied, resolve_read
from factory.tools.context import ToolContext

# §10.2 test_single argument: a file path or test id (pytest path::name[param], a
# Maven/Gradle filter). Anchored full match so nothing else can sneak in.
TEST_ARG_RE = re.compile(r"^[\w./@:\[\]#,=-]+$")

# Standing commands a builder may run directly. The full ``test`` suite is left to
# the gate; it runs only when it is literally the task's own ``check``.
BUILDER_RUN_NAMES = frozenset({"build", "lint", "test_single"})


def _check_name(task_check: str | None) -> str | None:
    """The command name of the task's check, e.g. 'build' or 'test_single'."""
    if not task_check:
        return None
    return task_check.split(":", 1)[0]


def runnable_names(commands: Commands | None, task_check: str | None) -> set[str]:
    """The command names a builder can actually run: the standing ones (plus the
    task's own check) that are set in commands.json. Empty = no ``run`` tool (§23.15)."""
    if commands is None:
        return set()
    names = set(BUILDER_RUN_NAMES)
    check = _check_name(task_check)
    if check:
        names.add(check)
    configured = {"build": commands.build, "lint": commands.lint, "test": commands.test,
                  "test_single": commands.test_single}
    return {n for n in names if configured.get(n)}


def _allowed_names(ctx: ToolContext) -> set[str]:
    return runnable_names(ctx.commands, ctx.task_check)


def run_command(ctx: ToolContext, args: dict[str, object]) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("run needs a command 'name'")
    if ctx.commands is None:
        raise Denied("no commands are configured for this run")
    allowed = _allowed_names(ctx)
    if name not in allowed:
        listed = ", ".join(sorted(allowed)) or "none (no commands are set for this repo yet)"
        raise Denied(f"command {name!r} is not available; you can run: {listed}. "
                     "The full test suite runs at the gate after you call finish.")
    command = _resolve(ctx, name, args.get("arg"))
    result = execute(
        command, ctx.workdir, ctx.env, ctx.command_timeout_s, ctx.tool_output_max_lines
    )
    return _format(command, result)


def _resolve(ctx: ToolContext, name: str, arg: object) -> str:
    commands = ctx.commands
    assert commands is not None
    if name == "test_single":
        return _test_single(ctx, arg)
    command = {"build": commands.build, "lint": commands.lint, "test": commands.test}.get(name)
    if not command:
        raise Denied(f"command {name!r} is not set in commands.json")
    return command


def _test_single(ctx: ToolContext, arg: object) -> str:
    commands = ctx.commands
    assert commands is not None
    if not commands.test_single:
        raise Denied("test_single is not set in commands.json")
    if not isinstance(arg, str) or not arg:
        raise ValueError("test_single needs an 'arg' (a test file path or id)")
    if not TEST_ARG_RE.match(arg):
        raise Denied(f"test_single arg has characters that are not allowed: {arg!r}")
    file_part = arg.split("::", 1)[0].split("[", 1)[0]
    if file_part and ("/" in file_part or "." in file_part):
        resolve_read(ctx.workdir, file_part)  # path policy: no escape, no secret file
    return commands.test_single.replace("{path}", arg)


def _format(command: str, result: object) -> str:
    assert hasattr(result, "exit_code")
    if getattr(result, "error", None):
        return f"$ {command}\ncommand did not run: {result.error}"
    if getattr(result, "timed_out", False):
        return f"$ {command}\n[timed out]\n{result.output}"
    status = f"exit code {result.exit_code}"
    body = result.output or "(no output)"
    return f"$ {command}\n[{status}]\n{body}"
