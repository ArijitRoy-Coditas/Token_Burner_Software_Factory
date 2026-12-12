"""QA agent tools (SPEC §11.8, §23.30): use the finished app as a user would.

The QA agent never reads source code. It may only:

- ``start_app`` / ``restart_app``: start the app in the gate worktree, either with
  ``commands.json.start`` or a command it proposes from the ticket. A proposed
  command must pass the commands.json danger check (§10.2), start with an allowed
  launcher (python, python3, node, npm), and use no absolute or ``..`` path; it
  runs with ``shlex.split`` (never a shell), the scrubbed env, its own process
  group, and ``{port}`` / ``{data_dir}`` filled in by code (a free loopback port,
  a scratch directory under ``.factory/`` that survives a restart);
- ``http_request``: one request to that app on 127.0.0.1 (a path, never a URL);
- ``call_function``: call a function of a module that is a file in the worktree,
  with JSON arguments, in a subprocess with a timeout;
- ``run_command``: run the project's own command-line program once (``python -m
  <project module> …``, ``python <project file>.py …`` or ``node <project file>``),
  with optional stdin, and see its exit code, stdout and stderr (§23.43). No
  ``-c``, no other module or file, no absolute or ``..`` path; ``shlex.split``,
  never a shell; the scrubbed env, its own process group and a timeout.

Every action except a (re)start names the acceptance criterion it checks and what
it expects **before** it runs, and code records the action and its real output as
evidence ``E<n>``. Verdicts are later checked against that evidence.
"""

import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from factory.models import QAEvidence
from factory.sandbox.commands import dangerous_reason

ALLOWED_LAUNCHERS = frozenset({"python", "python3", "node", "npm"})
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
BODY_MAX_CHARS = 1500
LOG_TAIL_CHARS = 1500
CALL_TIMEOUT_S = 15.0
CLI_OUTPUT_CHARS = 4000  # a --help page is often longer than an HTTP body
STDIN_MAX_CHARS = 2000
CLI_LAUNCHERS = frozenset({"python", "python3", "node"})
_NODE_SUFFIXES = (".js", ".mjs", ".cjs")
TEST_RUNNERS = frozenset({"pytest", "unittest", "coverage", "nose", "nose2", "tox", "doctest"})
RUN_TESTS_REFUSED = ("running tests is not your job: the factory's test gates already ran the suite. For a criterion "
                     "about tests, coverage or which code changed, give verdict not_testable with the reason "
                     "'about the change, not behaviour', and check the criteria about behaviour by using the program.")
_DOTTED = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_AC = re.compile(r"^AC-\d+$")
_MARK = "<<QA-RESULT>>"
_CALL_SCRIPT = f"""
import importlib, json, sys
sys.path.insert(0, '.')
p = json.load(sys.stdin)
try:
    fn = getattr(importlib.import_module(p['module']), p['function'])
    r = fn(*p['args'], **p['kwargs'])
    out = {{'ok': True, 'type': type(r).__name__, 'repr': repr(r)[:{BODY_MAX_CHARS}]}}
except BaseException as e:
    out = {{'ok': False, 'exception': type(e).__name__, 'message': str(e)[:500]}}
print({_MARK!r} + json.dumps(out))
"""


class QAToolError(ValueError):
    """A QA action that is refused or cannot run; the message goes to the model."""


@dataclass
class QASession:
    """One QA pass: the gate worktree, the app process and the evidence log."""

    workdir: Path
    env: Mapping[str, str]
    configured_start: str | None = None
    setup: str | None = None  # commands.setup (e.g. a DB migration), run before each start (§23.48)
    start_timeout_s: float = 30.0
    request_timeout_s: float = 10.0
    project_files: frozenset[str] | None = None  # tracked files: call_function may import only these
    evidence: list[QAEvidence] = field(default_factory=list)
    _proc: subprocess.Popen[bytes] | None = None
    _command: str | None = None
    _port: int | None = None

    @property
    def data_dir(self) -> Path:
        path = self.workdir / ".factory" / "qa-data"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def base_url(self) -> str | None:
        return f"http://127.0.0.1:{self._port}" if self._port and self.running else None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def record(self, action: str, request: str, output: str, criterion: str | None = None,
               expect: str = "") -> QAEvidence:
        ev = QAEvidence(id=f"E{len(self.evidence) + 1}", action=action, criterion=criterion,  # type: ignore[arg-type]
                        expect=expect, request=request, output=output)
        self.evidence.append(ev)
        return ev

    # --- the app process ----------------------------------------------------

    def start(self, command: str | None) -> str:
        """Start (or restart) the app; returns what the model sees."""
        chosen = (command or "").strip() or (self.configured_start or "")
        if not chosen:
            raise QAToolError("no start command: commands.json has none, so pass 'command' with the start "
                              "command from the ticket, using {port} for the port (and {data_dir} for any "
                              "data file path), e.g. python app.py --port {port} --db {data_dir}/app.db")
        argv = with_port_placeholder(self._argv(chosen, proposed=bool((command or "").strip())))
        self.stop()
        setup_note = self._run_setup()
        self._port = _free_port()
        filled = [a.replace("{port}", str(self._port)).replace("{data_dir}", str(self.data_dir)) for a in argv]
        log = self.data_dir / "app.log"
        env = {**self.env, "PORT": str(self._port), "HOST": "127.0.0.1"}
        with open(log, "ab") as out:
            try:
                self._proc = subprocess.Popen(filled, cwd=self.workdir, env=env, stdout=out, stderr=subprocess.STDOUT,
                                              stdin=subprocess.DEVNULL, start_new_session=True)
            except (FileNotFoundError, OSError) as exc:
                raise QAToolError(f"cannot start {filled[0]}: {exc}") from exc
        self._command = chosen
        return setup_note + self._wait_ready(" ".join(shlex.quote(a) for a in filled), log)

    def _run_setup(self) -> str:
        if not self.setup:
            return ""
        from factory.sandbox.commands import execute

        result = execute(self.setup, self.workdir, self.env, max(self.start_timeout_s, 120.0), 40)
        return "" if result.ok else f"(setup `{self.setup}` failed: {result.error or result.output[-800:]})\n"

    def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
                self._proc.wait(timeout=5)
            except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    self._proc.kill()
                self._proc.wait(timeout=5)
        self._proc = None

    def _argv(self, command: str, proposed: bool) -> list[str]:
        if reason := dangerous_reason(command):
            raise QAToolError(f"start command refused: {reason}")
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise QAToolError(f"cannot parse start command: {exc}") from exc
        if not argv:
            raise QAToolError("empty start command")
        if proposed:
            if argv[0] not in ALLOWED_LAUNCHERS:
                raise QAToolError(f"start command must begin with one of {sorted(ALLOWED_LAUNCHERS)}, "
                                  f"not {argv[0]!r}")
            _check_paths(argv[1:], "start command")
        return argv

    def module_files(self, module: str) -> list[str]:
        """The project files that ``module`` names (``pkg.mod`` → ``pkg/mod.py`` or
        ``pkg/mod/__init__.py``); empty if it is not a tracked file of this project."""
        rel = Path(*module.split("."))
        candidates = [rel.with_suffix(".py").as_posix(), (rel / "__init__.py").as_posix(),
                      (rel / "__main__.py").as_posix()]
        exists = [c for c in candidates if (self.workdir / c).is_file()]
        if self.project_files is not None:
            exists = [c for c in exists if c in self.project_files]
        return exists

    def project_file(self, path: str) -> bool:
        clean = Path(path).as_posix()
        if not (self.workdir / clean).is_file():
            return False
        return self.project_files is None or clean in self.project_files

    def _wait_ready(self, shown: str, log: Path) -> str:
        deadline = time.monotonic() + self.start_timeout_s
        url = f"http://127.0.0.1:{self._port}/"
        with httpx.Client(timeout=1.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                if self._proc is not None and (code := self._proc.poll()) is not None:
                    self._proc = None
                    raise QAToolError(f"the app exited (code {code}) before answering on {url}. "
                                      f"Command: {shown}\nlog:\n{_tail(log)}")
                try:
                    resp = client.get(url)
                    return f"app started: {shown}\nbase url: http://127.0.0.1:{self._port} (GET / -> HTTP {resp.status_code})"
                except httpx.TransportError:
                    time.sleep(0.2)
        tail = _tail(log)
        self.stop()
        raise QAToolError(f"the app did not answer on {url} within {self.start_timeout_s:.0f}s. "
                          f"Command: {shown}. The factory chose port {self._port}; the command must listen on "
                          "it, so write {port} where the port goes (it is also in the PORT environment "
                          f"variable).\nlog:\n{tail}")


def _check_paths(tokens: list[str], what: str) -> None:
    for token in tokens:
        bare = token.split("=", 1)[-1]
        if bare.startswith(("/", "~")) or ".." in Path(bare).parts:
            raise QAToolError(f"{what} may not use the path {token!r}: use a repo-relative path or {{data_dir}}")


_PORT_FLAGS = ("--port", "-p")


def with_port_placeholder(argv: list[str]) -> list[str]:
    """Use the factory's port when the command fixes its own (``--port 8000``,
    ``--port=8000``, ``-p 8000``): the factory picks a free port and waits on it,
    so a fixed number makes a healthy app look dead (§23.37)."""
    if any("{port}" in a for a in argv):
        return argv
    out = list(argv)
    for i, arg in enumerate(out):
        if arg in _PORT_FLAGS and i + 1 < len(out) and out[i + 1].isdigit():
            out[i + 1] = "{port}"
        elif arg.startswith("--port=") and arg[len("--port="):].isdigit():
            out[i] = "--port={port}"
    return out


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _tail(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-LOG_TAIL_CHARS:]
    except OSError:
        return ""


def _session(ctx: Any) -> QASession:
    session = getattr(ctx, "qa", None)
    if session is None:
        raise QAToolError("QA tools are not available in this job")
    return session


def _intent(args: dict[str, Any]) -> tuple[str, str]:
    """The criterion and expectation every checking action must state first."""
    criterion = args.get("criterion")
    expect = args.get("expect")
    if not isinstance(criterion, str) or not _AC.match(criterion.strip()):
        raise QAToolError("say which acceptance criterion this checks: criterion like 'AC-3'")
    if not isinstance(expect, str) or not expect.strip():
        raise QAToolError("before acting, state the result the ticket requires in 'expect' "
                          "(e.g. 'HTTP 201 and completed false')")
    return criterion.strip(), expect.strip()[:500]


# --- handlers (ctx, args) -> text -------------------------------------------


def start_app(ctx: Any, args: dict[str, Any]) -> str:
    session = _session(ctx)
    command = args.get("command") if isinstance(args.get("command"), str) else None
    try:
        text = session.start(command)
    except QAToolError as exc:
        ev = session.record("start_app", command or session.configured_start or "", f"failed: {exc}")
        return f"{ev.id}: {ev.output}"
    ev = session.record("start_app", session._command or "", text)
    return f"{ev.id}: {text}"


def restart_app(ctx: Any, args: dict[str, Any]) -> str:
    """Stop and start the app with the same command and data directory (persistence checks)."""
    session = _session(ctx)
    if session._command is None:
        raise QAToolError("start the app with start_app first")
    command = session._command if session._command != session.configured_start else None
    try:
        text = session.start(command)
    except QAToolError as exc:
        ev = session.record("restart_app", session._command or "", f"failed: {exc}")
        return f"{ev.id}: {ev.output}"
    ev = session.record("restart_app", session._command or "", "restarted (same data directory). " + text)
    return f"{ev.id}: {ev.output}"


def http_request(ctx: Any, args: dict[str, Any]) -> str:
    session = _session(ctx)
    criterion, expect = _intent(args)
    method = str(args.get("method") or "GET").upper()
    path = args.get("path")
    if method not in METHODS:
        raise QAToolError(f"method must be one of {sorted(METHODS)}")
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "://" in path:
        raise QAToolError("path must be an app path starting with '/', such as /api/tasks (never a URL)")
    if session.base_url is None:
        raise QAToolError("the app is not running: call start_app first")
    kwargs: dict[str, Any] = {}
    shown_body = ""
    if args.get("raw_body") is not None:
        raw = str(args["raw_body"])
        kwargs["content"] = raw.encode("utf-8")
        kwargs["headers"] = {"Content-Type": str(args.get("content_type") or "application/json")}
        shown_body = " raw " + raw[:300]
    elif "json" in args and args["json"] is not None:
        body = args["json"]
        if isinstance(body, str):  # a model often sends the object JSON-encoded (§23.32)
            try:
                decoded = json.loads(body)
            except ValueError:
                decoded = None
            if isinstance(decoded, (dict, list)):
                body = decoded
        kwargs["json"] = body
        shown_body = " json " + json.dumps(body)[:300]
    request = f"{method} {path}{shown_body}"
    try:
        with httpx.Client(base_url=session.base_url, timeout=session.request_timeout_s, trust_env=False,
                          follow_redirects=False) as client:
            resp = client.request(method, path, **kwargs)
        body = resp.text[:BODY_MAX_CHARS]
        output = (f"HTTP {resp.status_code} content-type: {resp.headers.get('content-type', '')}\n"
                  f"body: {body if body else '(empty)'}")
    except httpx.HTTPError as exc:
        output = f"no response: {type(exc).__name__}: {exc}"[:500]
    ev = session.record("http_request", request, output, criterion, expect)
    return f"{ev.id}: {request} -> {output}"


def call_function(ctx: Any, args: dict[str, Any]) -> str:
    session = _session(ctx)
    criterion, expect = _intent(args)
    module, function = args.get("module"), args.get("function")
    if not isinstance(module, str) or not _DOTTED.match(module):
        raise QAToolError("module must be a dotted module name such as calc or pkg.util")
    if not isinstance(function, str) or not _DOTTED.match(function) or "." in function or function.startswith("_"):
        raise QAToolError("function must be a public function name such as clamp")
    if not [f for f in session.module_files(module) if not f.endswith("__main__.py")]:
        raise QAToolError(f"module {module!r} is not a file of this project; call the project's own code only")
    call_args = args.get("args") if isinstance(args.get("args"), list) else []
    call_kwargs = args.get("kwargs") if isinstance(args.get("kwargs"), dict) else {}
    shown = ", ".join([json.dumps(a) for a in call_args] + [f"{k}={json.dumps(v)}" for k, v in call_kwargs.items()])
    request = f"{module}.{function}({shown})"
    python = shutil.which("python", path=session.env.get("PATH")) or shutil.which("python3", path=session.env.get("PATH"))
    if python is None:
        raise QAToolError("no python interpreter on the app's PATH")
    payload = json.dumps({"module": module, "function": function, "args": call_args, "kwargs": call_kwargs})
    try:
        proc = subprocess.run([python, "-c", _CALL_SCRIPT], cwd=session.workdir, env=dict(session.env),
                              input=payload, capture_output=True, text=True, timeout=CALL_TIMEOUT_S,
                              start_new_session=True)
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith(_MARK)), None)
        if line is None:
            output = f"no result (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-500:]}"
        else:
            data = json.loads(line[len(_MARK):])
            output = (f"returned {data['repr']} ({data['type']})" if data.get("ok")
                      else f"raised {data['exception']}: {data['message']}")
    except subprocess.TimeoutExpired:
        output = f"timed out after {CALL_TIMEOUT_S:.0f}s"
    ev = session.record("call_function", request, output, criterion, expect)
    return f"{ev.id}: {request} -> {output}"


def _cli_argv(session: QASession, command: str) -> list[str]:
    """The argv of a project CLI invocation, or QAToolError saying what is allowed."""
    allowed = ("run the project's own program: python -m <project module> [args], python <project file>.py "
               "[args] or node <project file> [args]")
    if reason := dangerous_reason(command):
        raise QAToolError(f"command refused: {reason}")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise QAToolError(f"cannot parse command: {exc}") from exc
    if len(argv) < 2 or argv[0] not in CLI_LAUNCHERS:
        raise QAToolError(allowed)
    if argv[0] == "node":
        target, rest = argv[1], argv[2:]
        if not target.endswith(_NODE_SUFFIXES) or not session.project_file(target):
            raise QAToolError(f"{target!r} is not a script of this project; " + allowed)
    elif argv[1] == "-m":
        if len(argv) < 3 or not _DOTTED.match(argv[2]) or not session.module_files(argv[2]):
            shown = argv[2] if len(argv) > 2 else ""
            if shown.split(".")[0] in TEST_RUNNERS:
                raise QAToolError(RUN_TESTS_REFUSED)
            raise QAToolError(f"module {shown!r} is not part of this project; " + allowed)
        target, rest = argv[2], argv[3:]
    else:
        target, rest = argv[1], argv[2:]
        if Path(target).name.startswith("test") or "tests" in Path(target).parts:
            raise QAToolError(RUN_TESTS_REFUSED)
        if target.startswith("-") or not target.endswith(".py") or not session.project_file(target):
            raise QAToolError(f"{target!r} is not a Python file of this project; " + allowed)
    _check_paths([target, *rest], "command")
    return argv


def run_command(ctx: Any, args: dict[str, Any]) -> str:
    session = _session(ctx)
    criterion, expect = _intent(args)
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise QAToolError("pass command, e.g. python -m tool --help")
    argv = [a.replace("{data_dir}", str(session.data_dir)) for a in _cli_argv(session, command.strip())]
    stdin = args.get("stdin")
    stdin = str(stdin)[:STDIN_MAX_CHARS] if stdin is not None else None
    launcher = shutil.which(argv[0], path=session.env.get("PATH"))
    if launcher is None and argv[0] == "python":
        launcher = shutil.which("python3", path=session.env.get("PATH"))
    if launcher is None:
        raise QAToolError(f"{argv[0]} is not on the app's PATH")
    request = " ".join(shlex.quote(a) for a in [argv[0], *argv[1:]]) + (" (stdin given)" if stdin else "")
    try:
        proc = subprocess.run([launcher, *argv[1:]], cwd=session.workdir, env=dict(session.env), input=stdin,
                              stdin=None if stdin is not None else subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=CALL_TIMEOUT_S, start_new_session=True)
        output = (f"exit {proc.returncode}\nstdout:\n{_clip(proc.stdout)}\nstderr:\n{_clip(proc.stderr)}")
    except subprocess.TimeoutExpired:
        output = f"timed out after {CALL_TIMEOUT_S:.0f}s"
    except OSError as exc:
        output = f"failed: cannot run {argv[0]}: {exc}"
    ev = session.record("run_command", request, output, criterion, expect)
    return f"{ev.id}: {request} -> {output}"


def _clip(text: str) -> str:
    if not text:
        return "(empty)"
    if len(text) <= CLI_OUTPUT_CHARS:
        return text.rstrip()
    return text[:CLI_OUTPUT_CHARS].rstrip() + f"\n… ({len(text) - CLI_OUTPUT_CHARS} more characters)"


HANDLERS = {
    "start_app": start_app,
    "restart_app": restart_app,
    "http_request": http_request,
    "call_function": call_function,
    "run_command": run_command,
}

_STR = {"type": "string"}
_INTENT = {
    "criterion": {"type": "string", "description": "The acceptance criterion this checks, e.g. AC-3."},
    "expect": {"type": "string", "description": "Written BEFORE acting: the result the ticket requires."},
}
SCHEMAS: dict[str, dict[str, Any]] = {
    "start_app": {
        "description": ("Start the finished app. Omit command to use the configured start command, or pass the "
                        "ticket's start command with {port} for the port and {data_dir} for data file paths."),
        "parameters": {"type": "object", "properties": {"command": _STR}},
    },
    "restart_app": {
        "description": "Stop and start the app again with the same command and data directory (persistence).",
        "parameters": {"type": "object", "properties": {}},
    },
    "http_request": {
        "description": ("Send one HTTP request to the running app. Use json for a JSON body, or raw_body for an "
                        "exact body string (e.g. invalid JSON)."),
        "parameters": {
            "type": "object",
            "properties": {**_INTENT, "method": _STR, "path": _STR, "json": {},
                           "raw_body": _STR, "content_type": _STR},
            "required": ["criterion", "expect", "method", "path"],
        },
    },
    "call_function": {
        "description": "Call a public function of a project module with JSON arguments; shows its return value or exception.",
        "parameters": {
            "type": "object",
            "properties": {**_INTENT, "module": _STR, "function": _STR,
                           "args": {"type": "array", "items": {}}, "kwargs": {"type": "object"}},
            "required": ["criterion", "expect", "module", "function"],
        },
    },
    "run_command": {
        "description": ("Run the project's own command-line program once and see its exit code, stdout and stderr: "
                        "python -m <project module> [args], python <project file>.py [args] or node <project file> "
                        "[args]. Optional stdin text."),
        "parameters": {
            "type": "object",
            "properties": {**_INTENT, "command": _STR, "stdin": _STR},
            "required": ["criterion", "expect", "command"],
        },
    },
}
