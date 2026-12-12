"""Test runner adapters (SPEC §11.6): detection, commands, running and parsing.

Detection and the command table (M1) feed `factory doctor --repo` (AC-1.5).
M3 adds: writing the adapter's ``test``/``test_single`` into commands.json,
running build/lint/test through the sandbox, parsing JUnit XML / ``go -json`` /
jest JSON to ``classname::name`` test ids, a generic failure-count fallback, and
recording ``baseline.json`` (§11.2) for the ratchet.
"""

import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.models import Baseline, Commands, Runner
from factory.sandbox.commands import execute, tail

JUNIT_DIR = ".factory"


@dataclass(frozen=True)
class RunnerCommands:
    runner: Runner
    test: str | None  # None for the generic runner: the Mapper supplies it at run time
    test_single: str | None
    env: dict[str, str] = field(default_factory=dict)
    junit_glob: str | None = None  # where JUnit XML lands; None = no JUnit (go, generic)


RUNNERS: dict[str, RunnerCommands] = {
    "pytest": RunnerCommands(
        "pytest", "pytest -q --junitxml=.factory/junit.xml",
        "pytest -q --junitxml=.factory/junit.xml {path}", junit_glob=".factory/junit.xml",
    ),
    "jest": RunnerCommands(
        "jest", "npx jest --ci --reporters=default --reporters=jest-junit",
        "npx jest --ci --reporters=default --reporters=jest-junit {path}",
        env={"JEST_JUNIT_OUTPUT_DIR": JUNIT_DIR}, junit_glob=".factory/junit.xml",
    ),
    "vitest": RunnerCommands(
        "vitest", "npx vitest run --reporter=junit --outputFile=.factory/junit.xml",
        "npx vitest run --reporter=junit --outputFile=.factory/junit.xml {path}",
        junit_glob=".factory/junit.xml",
    ),
    "maven": RunnerCommands(
        "maven", "mvn -q -B test", "mvn -q -B test -Dtest={path}",
        junit_glob="**/target/surefire-reports/*.xml",
    ),
    "gradle": RunnerCommands(
        "gradle", "./gradlew test --console=plain", "./gradlew test --console=plain --tests {path}",
        junit_glob="**/build/test-results/test/*.xml",
    ),
    "go": RunnerCommands("go", "go test ./... -json", "go test -json -run {path} ./..."),
    "generic": RunnerCommands("generic", None, None),
}

_PY_DEP_FILES = ("pyproject.toml", "setup.cfg", "setup.py", "Pipfile", "tox.ini")


@dataclass(frozen=True)
class Detected:
    commands: RunnerCommands
    build: str | None
    install: tuple[str, ...] = ()

    @property
    def runner(self) -> Runner:
        return self.commands.runner


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _package_json(repo: Path) -> dict[str, Any]:
    try:
        data = json.loads(_read(repo / "package.json") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _js_deps(package: dict[str, Any]) -> set[str]:
    deps: set[str] = set()
    for section in ("dependencies", "devDependencies"):
        value = package.get(section)
        if isinstance(value, dict):
            deps.update(value)
    return deps


def package_deps(directory: Path) -> set[str]:
    """Dependency names (dependencies + devDependencies) of ``directory/package.json``."""
    return _js_deps(_package_json(Path(directory)))


def _uses_pytest(repo: Path) -> bool:
    if (repo / "conftest.py").is_file() or (repo / "tests" / "conftest.py").is_file():
        return True
    files = [repo / name for name in _PY_DEP_FILES] + sorted(repo.glob("requirements*.txt"))
    return any(re.search(r"\bpytest\b", _read(f)) for f in files)


def detect_runner(repo: Path) -> Runner:
    """First match in the §11.6 table order; ``generic`` if nothing matches."""
    repo = Path(repo)
    js = _js_deps(_package_json(repo))
    if _uses_pytest(repo):
        return "pytest"
    if "jest" in js:
        return "jest"
    if "vitest" in js:
        return "vitest"
    if (repo / "pom.xml").is_file():
        return "maven"
    if any((repo / name).is_file() for name in ("build.gradle", "build.gradle.kts")):
        return "gradle"
    if (repo / "go.mod").is_file():
        return "go"
    return "generic"


def _node_build(repo: Path) -> str | None:
    scripts = _package_json(repo).get("scripts")
    if not isinstance(scripts, dict) or "build" not in scripts:
        return None
    if (repo / "pnpm-lock.yaml").is_file():
        return "pnpm run build"
    if (repo / "yarn.lock").is_file():
        return "yarn run build"
    return "npm run build"


def detect_build(repo: Path) -> str | None:
    """Build command from build files; None when the stack has no build step."""
    repo = Path(repo)
    if (repo / "package.json").is_file():
        return _node_build(repo)
    if (repo / "pom.xml").is_file():
        return "mvn -q -B -DskipTests compile"
    if (repo / "build.gradle").is_file() or (repo / "build.gradle.kts").is_file():
        return "./gradlew assemble --console=plain" if (repo / "gradlew").is_file() else "gradle assemble --console=plain"
    if (repo / "go.mod").is_file():
        return "go build ./..."
    return None


# Install commands (SPEC §6.2 ``install``, §10.5): first lockfile wins per ecosystem.
_JS_LOCKFILES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("pnpm-lock.yaml",), "pnpm install --frozen-lockfile"),
    (("yarn.lock",), "yarn install --frozen-lockfile"),
    (("bun.lock", "bun.lockb"), "bun install --frozen-lockfile"),
    (("package-lock.json", "npm-shrinkwrap.json"), "npm ci --no-audit --no-fund"),
)
_JS_NO_LOCKFILE = "npm install --no-package-lock --no-audit --no-fund"
_PY_LOCKFILES: tuple[tuple[str, str], ...] = (
    ("uv.lock", "uv sync --frozen --all-extras"),
    ("poetry.lock", "poetry install --no-interaction --all-extras"),
    ("Pipfile.lock", "pipenv install --dev --deploy"),
)
VENV_CREATE = "python3 -m venv .venv"


def _js_install(repo: Path) -> list[str]:
    if not (repo / "package.json").is_file():
        return []
    for names, command in _JS_LOCKFILES:
        if any((repo / name).is_file() for name in names):
            return [command]
    return [_JS_NO_LOCKFILE]  # writes no lockfile, so the clone stays clean


def _py_install(repo: Path) -> list[str]:
    for name, command in _PY_LOCKFILES:
        if (repo / name).is_file():
            return [command]
    requirements = sorted(p.name for p in repo.glob("requirements*.txt") if p.is_file())
    if not requirements:
        return []
    files = " ".join(f"-r {name}" for name in requirements)
    return [VENV_CREATE, f".venv/bin/python -m pip install --disable-pip-version-check -q {files}"]


# A web app often keeps its parts in folders with their own package.json
# (server/ + client/, backend/ + frontend/, apps/web …). Each such folder is
# installed in place, unless the root declares workspaces (its install covers them).
_JS_IN_DIR = {
    "pnpm install --frozen-lockfile": "pnpm --dir {d} install --frozen-lockfile",
    "yarn install --frozen-lockfile": "yarn --cwd {d} install --frozen-lockfile",
    "bun install --frozen-lockfile": "bun install --cwd {d} --frozen-lockfile",
    "npm ci --no-audit --no-fund": "npm ci --prefix {d} --no-audit --no-fund",
    _JS_NO_LOCKFILE: "npm install --prefix {d} --no-package-lock --no-audit --no-fund",
}
_SKIP_DIRS = {"node_modules", "dist", "build", "coverage", "vendor", "target"}
_SAFE_DIR = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?$")
MAX_JS_PACKAGES = 8


def node_packages(repo: Path) -> list[str]:
    """Repo-relative folders (depth 1, or 2 under apps/ packages/ services/) with
    their own package.json, sorted; empty when the root uses workspaces."""
    repo = Path(repo)
    root = _package_json(repo)
    if root.get("workspaces") or (repo / "pnpm-workspace.yaml").is_file():
        return []
    found: list[str] = []
    for child in sorted(repo.iterdir()) if repo.is_dir() else []:
        if not child.is_dir() or child.is_symlink() or child.name.startswith(".") or child.name in _SKIP_DIRS:
            continue
        if (child / "package.json").is_file():
            found.append(child.name)
        elif child.name in ("apps", "packages", "services"):
            found += [f"{child.name}/{g.name}" for g in sorted(child.iterdir())
                      if g.is_dir() and not g.is_symlink() and (g / "package.json").is_file()]
    return [d for d in found if _SAFE_DIR.match(d)][:MAX_JS_PACKAGES]


def detect_install(repo: Path) -> list[str]:
    """Commands that install a fresh clone's dependencies into ``node_modules``
    and ``.venv``, run in order: the root, then each folder with its own
    package.json (``node_packages``). Empty when nothing needs installing (Maven,
    Gradle and Go fetch dependencies during the build)."""
    repo = Path(repo)
    nested = [_JS_IN_DIR[cmd].format(d=d) for d in node_packages(repo) for cmd in _js_install(repo / d)]
    return _js_install(repo) + nested + _py_install(repo)


def detect(repo: Path) -> Detected:
    return Detected(RUNNERS[detect_runner(repo)], detect_build(repo), tuple(detect_install(repo)))


# --- adapter writes test commands into commands.json (§11.6) --------------
# "These commands are written into commands.json.test by the adapter (the Mapper
# never overrides them)." Only the generic runner keeps the Mapper's values.


def write_test_commands(commands: Commands) -> Commands:
    """Return a copy of ``commands`` with ``test``/``test_single`` set from the
    runner adapter. The generic runner keeps whatever the Mapper supplied."""
    adapter = RUNNERS[commands.runner]
    if adapter.runner == "generic":
        return commands.model_copy()
    return commands.model_copy(update={"test": adapter.test, "test_single": adapter.test_single})


# --- running a project's commands and parsing results ---------------------


@dataclass(frozen=True)
class RunEnv:
    """Where and how to run a project's build/lint/test commands."""

    workdir: Path
    env: Mapping[str, str]
    timeout_s: float = 600.0
    max_lines: int = 200


@dataclass
class CmdOutcome:
    """A build or lint run. ``ran`` is False when no command is defined."""

    ran: bool
    exit_code: int | None = None
    output_tail: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.ran and self.exit_code == 0


@dataclass
class LintOutcome(CmdOutcome):
    error_count: int | None = None  # parsed error count, else None (use exit code)


@dataclass
class TestOutcome:
    """Results of the full test suite. ``parsed`` means per-test ids are available
    (every runner but ``generic``); otherwise only ``failure_count``/``exit_code``
    drive the ratchet."""

    ran: bool
    parsed: bool = False
    passing: set[str] = field(default_factory=set)
    failing: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    rerun_args: dict[str, str] = field(default_factory=dict)  # test id -> test_single arg
    failure_count: int | None = None  # generic runner
    exit_code: int | None = None
    output_tail: str = ""
    duration_s: float = 0.0
    timed_out: bool = False

    @property
    def all_ids(self) -> set[str]:
        return self.passing | self.failing | self.skipped


_FULL_OUTPUT_LINES = 1_000_000  # effectively untruncated, for JSON/count parsing


def _elapsed(start: float, end: float) -> float:
    return round(max(0.0, end - start), 3)


def run_build(commands: Commands, renv: RunEnv) -> CmdOutcome:
    if not commands.build:
        return CmdOutcome(ran=False)
    return _run_simple(commands.build, renv)


def _run_simple(command: str, renv: RunEnv) -> CmdOutcome:

    start = time.monotonic()
    result = execute(command, renv.workdir, renv.env, renv.timeout_s, renv.max_lines)
    return CmdOutcome(
        ran=True, exit_code=result.exit_code, output_tail=result.output,
        duration_s=_elapsed(start, time.monotonic()), timed_out=result.timed_out,
        error=result.error,
    )


# eslint "✖ 7 problems (3 errors, 4 warnings)"; ruff "Found 5 errors"; flake8 has no
# summary line, so it stays unparsable and the exit-code ratchet is used instead.
_LINT_COUNT_RES = (
    re.compile(r"\((\d+)\s+errors?\b"),
    re.compile(r"\bFound\s+(\d+)\s+errors?\b"),
    re.compile(r"(\d+)\s+errors?\b"),
)


_TS_ERROR_LINE = re.compile(r"\berror TS\d+:")


def parse_lint_errors(output: str) -> int | None:
    """Error count from a linter's or type checker's output, or None when it can't be
    parsed. ``tsc`` without a terminal prints no summary: its ``error TSnnnn:`` lines count."""
    for pattern in _LINT_COUNT_RES:
        match = pattern.search(output)
        if match:
            return int(match.group(1))
    ts = len(_TS_ERROR_LINE.findall(output))
    return ts if ts else None


def run_lint(commands: Commands, renv: RunEnv) -> LintOutcome:
    """Lint and the type check together (§23.50): the error counts add up, the worst
    exit code counts, so neither may get worse than at the baseline."""
    parts = [c for c in (commands.lint, commands.typecheck) if c]
    if not parts:
        return LintOutcome(ran=False)
    runs = [_run_simple(c, renv) for c in parts]
    counts = [parse_lint_errors(r.output_tail) for r in runs]
    worst = max(runs, key=lambda r: (r.exit_code or 0) if r.exit_code is not None else 99)
    return LintOutcome(
        ran=True, exit_code=worst.exit_code,
        output_tail="\n".join(f"$ {c}\n{r.output_tail}" for c, r in zip(parts, runs)) if len(runs) > 1
        else runs[0].output_tail,
        duration_s=sum(r.duration_s for r in runs), timed_out=any(r.timed_out for r in runs),
        error=next((r.error for r in runs if r.error), None),
        error_count=None if any(n is None for n in counts) else sum(counts),  # type: ignore[arg-type]
    )


def _junit_files(workdir: Path, adapter: RunnerCommands) -> list[Path]:
    if not adapter.junit_glob:
        return []
    return sorted(p for p in workdir.glob(adapter.junit_glob) if p.is_file())


def _clean_junit(workdir: Path, adapter: RunnerCommands) -> None:
    """Delete stale JUnit files so a run never parses previous results (§11.6)."""
    for path in _junit_files(workdir, adapter):
        try:
            path.unlink()
        except OSError:
            pass


def _runnable_arg(classname: str, name: str, file_attr: str | None, runner: Runner) -> str:
    """Best-effort ``test_single`` arg to re-run one test (flaky re-run, §11.2)."""
    if runner in ("jest", "vitest") and file_attr:
        return file_attr
    if runner == "pytest":
        if file_attr:
            return f"{file_attr}::{name}"
        return f"{classname.replace('.', '/')}.py::{name}" if classname else name
    if runner == "go":
        return name
    if runner in ("maven", "gradle"):
        return f"{classname}#{name}" if classname else name
    return file_attr or name


def parse_junit_text(text: str, runner: Runner = "generic") -> tuple[set[str], set[str], set[str], dict[str, str]]:
    """Parse one JUnit XML document into (passing, failing, skipped, rerun_args)."""
    passing: set[str] = set()
    failing: set[str] = set()
    skipped: set[str] = set()
    rerun: dict[str, str] = {}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return passing, failing, skipped, rerun
    for tc in root.iter("testcase"):
        classname = tc.get("classname", "") or ""
        name = tc.get("name", "") or ""
        file_attr = tc.get("file")
        tid = f"{classname}::{name}" if classname else (f"{file_attr}::{name}" if file_attr else f"::{name}")
        tags = {child.tag for child in tc}
        if {"failure", "error"} & tags:
            failing.add(tid)
        elif "skipped" in tags:
            skipped.add(tid)
        else:
            passing.add(tid)
        rerun[tid] = _runnable_arg(classname, name, file_attr, runner)
    return passing, failing, skipped, rerun


def parse_go_json(stdout: str) -> tuple[set[str], set[str], set[str], dict[str, str]]:
    """Parse ``go test -json`` output into per-test results (``package::Test``)."""
    status: dict[str, str] = {}
    rerun: dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        test, action = event.get("Test"), event.get("Action")
        if not test or action not in ("pass", "fail", "skip"):
            continue
        tid = f"{event.get('Package', '')}::{test}"
        status[tid] = action
        rerun[tid] = test
    passing = {t for t, a in status.items() if a == "pass"}
    failing = {t for t, a in status.items() if a == "fail"}
    skipped = {t for t, a in status.items() if a == "skip"}
    return passing, failing, skipped, rerun


# Generic runner: failures parsed from output (pytest/jest/mocha style summaries).
_FAILURE_COUNT_RES = (
    re.compile(r"(\d+)\s+failed\b"),
    re.compile(r"(\d+)\s+failing\b"),
    re.compile(r"(\d+)\s+failures?\b"),
    re.compile(r"Tests?:.*?(\d+)\s+failed", re.IGNORECASE),
    re.compile(r"(?m)^#\s*fail\s+(\d+)\s*$"),  # node --test / TAP
)


def parse_failure_count(output: str) -> int | None:
    for pattern in _FAILURE_COUNT_RES:
        match = pattern.search(output)
        if match:
            return int(match.group(1))
    return None


def _merge_results(parts: list[tuple[set[str], set[str], set[str], dict[str, str]]]):
    passing: set[str] = set()
    failing: set[str] = set()
    skipped: set[str] = set()
    rerun: dict[str, str] = {}
    for p, f, s, r in parts:
        passing |= p
        failing |= f
        skipped |= s
        rerun.update(r)
    passing -= failing  # a test that failed in any shard is not passing
    skipped -= failing
    skipped -= passing
    return passing, failing, skipped, rerun


def run_setup(commands: Commands, renv: RunEnv) -> str:
    """Run ``commands.setup`` (e.g. the repo's database migration) before tests or the
    app (§23.48). Returns "" when it is unset or worked, else a note with its output
    tail, which goes in front of the test output so the Builder sees why."""
    if not commands.setup:
        return ""
    result = execute(commands.setup, renv.workdir, renv.env, renv.timeout_s, renv.max_lines)
    if result.ok:
        return ""
    why = result.error or ("timed out" if result.timed_out else f"exit {result.exit_code}")
    return f"setup `{commands.setup}` failed ({why}) before the tests:\n{tail(result.output, 40)}\n---\n"


def run_tests(commands: Commands, renv: RunEnv) -> TestOutcome:
    """Run the full suite and parse it to per-test ids (or counts for generic)."""

    adapter = RUNNERS[commands.runner]
    command = commands.test
    if not command:
        return TestOutcome(ran=False)
    setup_note = run_setup(commands, renv)
    _clean_junit(renv.workdir, adapter)
    run_env = dict(renv.env)
    run_env.update(adapter.env)
    start = time.monotonic()
    result = execute(command, renv.workdir, run_env, renv.timeout_s, _FULL_OUTPUT_LINES)
    duration = _elapsed(start, time.monotonic())
    display_tail = setup_note + tail(result.output, renv.max_lines)
    base = dict(
        ran=True, exit_code=result.exit_code, output_tail=display_tail,
        duration_s=duration, timed_out=result.timed_out,
    )
    if commands.runner == "go":
        p, f, s, r = parse_go_json(result.output)
        return TestOutcome(parsed=True, passing=p, failing=f, skipped=s, rerun_args=r, **base)
    if commands.runner == "generic":
        return TestOutcome(parsed=False, failure_count=parse_failure_count(result.output), **base)
    # JUnit runners: results come from the XML files, not stdout.
    files = _junit_files(renv.workdir, adapter)
    if not files and commands.runner == "jest":
        files = _jest_json_fallback(commands, renv, run_env)
    parts = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parts.append(
            _parse_jest_json(text, commands.runner) if path.suffix == ".json"
            else parse_junit_text(text, commands.runner)
        )
    if not parts:  # the runner produced no results we can read: fall back to counts
        return TestOutcome(parsed=False, failure_count=parse_failure_count(result.output), **base)
    p, f, s, r = _relative_ids(_merge_results(parts), renv.workdir)
    return TestOutcome(parsed=True, passing=p, failing=f, skipped=s, rerun_args=r, **base)


def _relative_ids(results, workdir: Path):  # noqa: ANN001, ANN202
    """Test ids and re-run args relative to the workdir. Jest's JSON (and some JUnit
    ``file`` attributes) name test files by absolute path, so the same test in the
    baseline clone and in a task worktree would get different ids and every baseline
    test would look "now failing" (live run 20261212-111604, §23.49)."""
    prefixes = sorted({str(Path(workdir)) + "/", str(Path(workdir).resolve()) + "/"}, key=len, reverse=True)

    def rel(text: str) -> str:
        for prefix in prefixes:
            if text.startswith(prefix):
                return text[len(prefix):]
        return text

    passing, failing, skipped, rerun = results
    return ({rel(t) for t in passing}, {rel(t) for t in failing}, {rel(t) for t in skipped},
            {rel(k): rel(v) for k, v in rerun.items()})


def _jest_json_fallback(commands: Commands, renv: RunEnv, run_env: dict[str, str]) -> list[Path]:
    """jest-junit missing: re-run with ``--json --outputFile`` and parse that (§11.6)."""
    out = renv.workdir / JUNIT_DIR / "jest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    command = "npx jest --ci --json --outputFile=.factory/jest.json"
    execute(command, renv.workdir, run_env, renv.timeout_s, _FULL_OUTPUT_LINES)
    return [out] if out.is_file() else []


def _parse_jest_json(text: str, runner: Runner) -> tuple[set[str], set[str], set[str], dict[str, str]]:
    passing: set[str] = set()
    failing: set[str] = set()
    skipped: set[str] = set()
    rerun: dict[str, str] = {}
    try:
        data = json.loads(text)
    except ValueError:
        return passing, failing, skipped, rerun
    for suite in data.get("testResults", []):
        file_attr = suite.get("name")
        for case in suite.get("assertionResults", []):
            title = case.get("fullName") or case.get("title") or ""
            tid = f"{file_attr}::{title}" if file_attr else f"::{title}"
            status = case.get("status")
            if status == "passed":
                passing.add(tid)
            elif status in ("pending", "skipped", "todo"):
                skipped.add(tid)
            else:
                failing.add(tid)
            rerun[tid] = file_attr or title
    return passing, failing, skipped, rerun


def run_test_single(commands: Commands, renv: RunEnv, arg: str) -> bool:
    """Run one test via ``test_single``. True if it passed (exit 0)."""
    template = commands.test_single
    if not template:
        return False
    command = template.replace("{path}", arg)
    run_setup(commands, renv)
    result = execute(command, renv.workdir, {**renv.env, **RUNNERS[commands.runner].env},
                     renv.timeout_s, renv.max_lines)
    return result.exit_code == 0


def run_test_target(commands: Commands, renv: RunEnv, arg: str) -> TestOutcome:
    """Run one target via ``test_single`` and parse per-test results like
    :func:`run_tests` (hidden tests, §11.7 step 3). ``ran`` is False when the
    runner has no ``test_single``."""
    if not commands.test_single:
        return TestOutcome(ran=False)
    return run_tests(commands.model_copy(update={"test": commands.test_single.replace("{path}", arg)}), renv)


def junit_messages(workdir: Path, runner: Runner) -> dict[str, str]:
    """Test id -> the ``message`` attribute of its JUnit ``failure``/``error``
    (never the element text: that holds stack traces and code frames, §6.8)."""
    messages: dict[str, str] = {}
    for path in _junit_files(workdir, RUNNERS[runner]):
        try:
            root = ET.fromstring(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ET.ParseError):
            continue
        for tc in root.iter("testcase"):
            classname, name, file_attr = tc.get("classname", "") or "", tc.get("name", "") or "", tc.get("file")
            tid = f"{classname}::{name}" if classname else (f"{file_attr}::{name}" if file_attr else f"::{name}")
            for child in tc:
                if child.tag in ("failure", "error"):
                    messages[tid] = child.get("message", "") or child.tag
                    break
    return messages


# --- baseline recording (§11.2), reusable by the baseline station ---------


def record_baseline(commands: Commands, renv: RunEnv) -> Baseline:
    """Run build, lint and the full suite on the factory clone and record what
    works, so the ratchet (§11.2) can allow a red baseline."""
    build = run_build(commands, renv)
    lint = run_lint(commands, renv)
    tests = run_tests(commands, renv)
    return Baseline(
        runner=commands.runner,
        build_passed=None if not build.ran else build.ok,
        build_exit_code=build.exit_code,
        lint_error_count=lint.error_count,
        lint_exit_code=lint.exit_code if lint.ran else None,
        passing_tests=sorted(tests.passing),
        all_tests=sorted(tests.all_ids),
        test_parsed=tests.parsed,
        test_failure_count=tests.failure_count,
        test_exit_code=tests.exit_code,
    )
