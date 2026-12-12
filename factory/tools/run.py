"""run: execute a named command from commands.json (SPEC §8.4, §10.2).

Agents never run arbitrary shell. ``run`` takes a command **name** (``build``,
``lint``, ``test_single``, or the task's ``check``); the string comes from
``commands.json`` and is executed with ``shlex.split`` and no shell. A
``test_single`` ``arg`` must match the §10.2 pattern and its file part must pass
the read path policy.
"""

import re

from factory.install import run_install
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


def _install_available(commands: Commands | None) -> bool:
    return commands is not None and commands.new_project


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
                  "test_single": commands.test_single, "setup": commands.setup, "typecheck": commands.typecheck}
    names.update({"setup", "typecheck"})  # e.g. apply a new database migration before running a test (§23.48)
    out = {n for n in names if configured.get(n)}
    if _install_available(commands):
        out.add("install")  # a new project installs what its manifest declares (§23.49)
    return out


def _allowed_names(ctx: ToolContext) -> set[str]:
    return runnable_names(ctx.commands, ctx.task_check)


def run_command(ctx: ToolContext, args: dict[str, object]) -> str:
    name = args.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("run needs a command 'name'")
    if ctx.commands is None:
        raise Denied("no commands are configured for this run")
    if name in ("mkdir", "md"):
        return make_folders(ctx, args.get("arg") or args.get("path") or "")
    allowed = _allowed_names(ctx)
    prefix = ""
    if name not in allowed and name in ("test", "test_single", "build", "lint") and "install" in allowed:
        # A new project not installed yet: install first, as the gate would (§23.49).
        prefix = _install(ctx) + "\n\n"
        allowed = _allowed_names(ctx)
        if name not in allowed:
            return prefix + f"{name!r} is still not available after the install: add a {name!r} script to package.json"
    if name not in allowed:
        listed = ", ".join(sorted(allowed)) or "none (no commands are set for this repo yet)"
        hint = " write_file creates any missing folders itself." if name in ("mkdir", "touch", "md") else ""
        raise Denied(f"command {name!r} is not available; you can run: {listed}.{hint} "
                     "The full test suite runs at the gate after you call finish.")
    if name == "install":
        return _install(ctx)
    command = _resolve(ctx, name, args.get("arg"))
    result = execute(
        command, ctx.workdir, ctx.env, ctx.command_timeout_s, ctx.tool_output_max_lines
    )
    return prefix + _format(command, result)


def _install(ctx: ToolContext) -> str:
    """New project (§23.17, §23.49): install what the manifest declares, with the same
    detected commands and checks the gate uses, then re-detect the commands so
    ``run test`` / ``test_single`` work in this same builder run."""
    from factory.gates.runner import detect, write_test_commands
    from factory.sandbox.commands import dangerous_reason
    from factory.sandbox.env import workdir_env

    detected = detect(ctx.workdir)
    if not detected.install:
        return "nothing to install: write package.json (or requirements.txt) first"
    outputs = []
    for command in detected.install:
        if reason := dangerous_reason(command):
            return f"install refused: {reason}"
        result = run_install(command, ctx.workdir, ctx.env, ctx.command_timeout_s, ctx.tool_output_max_lines)
        outputs.append(_format(command, result))
        if not result.ok:
            return "\n".join(outputs) + "\ninstall failed: fix the manifest (names and versions) and run install again"
    commands = ctx.commands
    if commands is not None:
        updated = write_test_commands(commands.model_copy(update={
            "runner": detected.runner, "install": list(detected.install),
            "build": commands.build or detected.build, "test": None, "test_single": None}))
        ctx.commands = updated
        ctx.env = {**ctx.env, **workdir_env(ctx.workdir, dict(ctx.env).get("PATH"))}
    runnable = ", ".join(sorted(runnable_names(ctx.commands, ctx.task_check))) or "none"
    return "\n".join(outputs) + f"\ninstalled. You can now run: {runnable}"


def _resolve(ctx: ToolContext, name: str, arg: object) -> str:
    commands = ctx.commands
    assert commands is not None
    if name == "test_single":
        return _test_single(ctx, arg)
    command = {"build": commands.build, "lint": commands.lint, "test": commands.test,
               "setup": commands.setup, "typecheck": commands.typecheck}.get(name)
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
    arg = arg.strip()
    if not TEST_ARG_RE.match(arg) and arg.split() and TEST_ARG_RE.match(arg.split()[0]):
        arg = arg.split()[0]  # "tests/x.test.js -t name": the file is enough (§23.49)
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


def make_folders(ctx: ToolContext, raw: object) -> str:
    """``mkdir``: create folders in the worktree under the write path policy (§23.49).
    Harmless (git ignores empty folders), and saves a denied call; write_file would
    create them anyway."""
    from factory.sandbox.paths import resolve_write

    if getattr(ctx, "write_base", None) is None:
        raise Denied("this role cannot create folders")
    names = [p for p in str(raw).split() if p and not p.startswith("-")]
    if not names:
        raise ValueError("mkdir needs a folder path as 'arg'")
    made = []
    for name in names[:10]:
        target = resolve_write(ctx.write_base, name.rstrip("/") or ".")
        target.mkdir(parents=True, exist_ok=True)
        made.append(name)
    return f"created {', '.join(made)} (write_file also creates missing folders itself)"

