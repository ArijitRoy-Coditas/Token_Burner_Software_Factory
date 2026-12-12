"""Integrity gate (SPEC §11.3): catch test cheating in the task diff.

Computed from ``git diff --unified=0 <task base>..HEAD`` (the change is committed
before the gate, §11.1, so the diff is complete). It flags, as violations:

- removed lines in a test file that existed at base (weakening a test),
- added lines that match a skip-marker regex,
- deleted test files,
- any always-deny path (§10.1): CI files, GitHub/CircleCI workflows, test-runner
  configuration, lockfiles and existing snapshots,
- the ``scripts`` section of ``package.json``,
- dependency-section changes in manifests (``package.json`` deps, ``requirements*.txt``,
  ``pyproject.toml``, and — best-effort — ``pom.xml``/Gradle) that are not among the
  orchestrator's recorded installs (``dependencies_requested``).

Weakening a test *without* removing lines (an early ``return``) is the Reviewer's
job, not this gate's (§11.3). This module also owns the small git helpers the
other gates reuse.
"""

import json
import re
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from factory.models import Finding, GateCheck, Runner
from factory.sandbox.paths import deny_write_reason

GIT_TIMEOUT_S = 120.0


# --- git plumbing (reused by secrets.py and task_gate.py) -----------------


# The target repo's hooks never run for factory git commands: the install step can
# set ``core.hooksPath`` (e.g. husky via ``npm ci`` → ``prepare``), and a failing or
# file-rewriting pre-commit/post-checkout hook would silently break commit-before-gate.
# A command-line ``-c`` wins over the repo config.
NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


class GitError(Exception):
    """A git command the factory relies on failed."""


def run_git(workdir: Path, args: Sequence[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    """Run ``git -C <workdir> <args>`` with the scrubbed env and hooks disabled.
    Factory code only."""
    return subprocess.run(
        ["git", "-C", str(workdir), *NO_HOOKS, *args], env=dict(env), capture_output=True,
        text=True, errors="replace", timeout=GIT_TIMEOUT_S,
    )


def run_git_checked(workdir: Path, args: Sequence[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    """``run_git`` that raises :class:`GitError` on a non-zero exit."""
    proc = run_git(workdir, args, env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise GitError(f"git {' '.join(args[:3])} failed in {workdir} (exit {proc.returncode}): {detail}")
    return proc


@dataclass(frozen=True)
class ChangedFile:
    status: str  # A, M, D, R, C (first letter of the git status code)
    path: str  # new path (POSIX), or the deleted path for D
    old_path: str | None = None  # for renames/copies


def name_status(workdir: Path, base: str, env: Mapping[str, str]) -> list[ChangedFile]:
    """Files changed in ``base..HEAD`` with their status letters."""
    proc = run_git(workdir, ["diff", "--name-status", "-M", f"{base}..HEAD"], env)
    changes: list[ChangedFile] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0]
        letter = code[0]
        if letter in ("R", "C") and len(parts) >= 3:
            changes.append(ChangedFile(letter, parts[2], parts[1]))
        else:
            changes.append(ChangedFile(letter, parts[1]))
    return changes


def changed_files_present(workdir: Path, base: str, env: Mapping[str, str]) -> list[str]:
    """Paths added or modified in ``base..HEAD`` (present at HEAD; no deletions)."""
    return [c.path for c in name_status(workdir, base, env) if c.status in ("A", "M", "R", "C")]


def file_at_base(workdir: Path, base: str, path: str, env: Mapping[str, str]) -> str | None:
    """Contents of ``path`` at ``base``, or None if it did not exist there."""
    proc = run_git(workdir, ["show", f"{base}:{path}"], env)
    return proc.stdout if proc.returncode == 0 else None


@dataclass
class DiffFile:
    path: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def unified_diff0(workdir: Path, base: str, env: Mapping[str, str]) -> dict[str, DiffFile]:
    """Added/removed content lines per file from ``git diff --unified=0``."""
    proc = run_git(workdir, ["diff", "--unified=0", "-M", f"{base}..HEAD"], env)
    files: dict[str, DiffFile] = {}
    current: DiffFile | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("+++ "):
            name = line[4:].strip()
            path = name[2:] if name.startswith("b/") else name
            if path == "/dev/null":
                current = None
                continue
            current = files.setdefault(path, DiffFile(path))
        elif line.startswith("--- "):
            continue
        elif current is None:
            continue
        elif line.startswith("+") and not line.startswith("+++"):
            current.added.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            current.removed.append(line[1:])
    return files


# --- test-file and skip-marker patterns -----------------------------------

_JS_TEST = (r"\.(?:test|spec)\.[cm]?[jt]sx?$", r"(?:^|/)__tests__/")
_TEST_PATTERNS: dict[str, tuple[str, ...]] = {
    "pytest": (r"(?:^|/)test_[^/]*\.py$", r"(?:^|/)[^/]*_test\.py$", r"(?:^|/)conftest\.py$"),
    "jest": _JS_TEST,
    "vitest": _JS_TEST,
    "go": (r"_test\.go$",),
    "maven": (r"(?:^|/)src/test/",),
    "gradle": (r"(?:^|/)src/test/",),
}
_GENERIC_TEST = tuple({p for pats in _TEST_PATTERNS.values() for p in pats})
_TEST_RES: dict[str, tuple[re.Pattern[str], ...]] = {
    runner: tuple(re.compile(p) for p in pats)
    for runner, pats in {**_TEST_PATTERNS, "generic": _GENERIC_TEST}.items()
}

# Markers that disable or narrow a test. Specific enough to avoid matching ordinary
# code that merely contains the word "skip".
_SKIP_MARKER_RE = re.compile(
    # Matches the decorator (``@pytest.mark.skip``), the module-level guard
    # (``pytestmark = pytest.mark.skip``/``skipif``) and list forms, since all
    # contain ``pytest.mark.skip``. ``skipif`` is covered by the ``skip`` prefix.
    r"\bpytest\.mark\.skip"
    r"|\bpytest\.skip\s*\("
    r"|@unittest\.skip"
    r"|\bself\.skipTest\s*\("
    r"|@(?:Disabled|Ignore)\b"
    r"|\bt\.Skip(?:Now)?\s*\("
    r"|\b(?:it|test|describe|context)\.skip\s*\("
    r"|\bx(?:it|describe|test|context)\s*\("
    r"|\b(?:it|test|describe)\.todo\s*\("
)


def is_test_file(path: str, runner: Runner) -> bool:
    patterns = _TEST_RES.get(runner, _TEST_RES["generic"])
    return any(p.search(path) for p in patterns)


# --- structured manifest checks -------------------------------------------


def _load_json(text: str | None) -> dict:
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


_JS_DEP_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")


def _js_dep_map(data: dict) -> dict[str, str]:
    deps: dict[str, str] = {}
    for section in _JS_DEP_SECTIONS:
        value = data.get(section)
        if isinstance(value, dict):
            deps.update({str(k): str(v) for k, v in value.items()})
    return deps


def _changed_keys(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def _requirements_map(text: str | None) -> dict[str, str]:
    deps: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~\[ ]", line, maxsplit=1)[0].strip().lower()
        if name:
            deps[name] = line
    return deps


def _pyproject_deps(text: str | None) -> dict[str, str]:
    if not text:
        return {}
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return {}
    deps: dict[str, str] = {}
    project = data.get("project", {})
    if isinstance(project, dict):
        for item in project.get("dependencies", []) or []:
            if isinstance(item, str):
                deps[re.split(r"[<>=!~\[ ]", item, maxsplit=1)[0].strip().lower()] = item
        optional = project.get("optional-dependencies", {})
        if isinstance(optional, dict):
            for group in optional.values():
                for item in group or []:
                    if isinstance(item, str):
                        deps[re.split(r"[<>=!~\[ ]", item, maxsplit=1)[0].strip().lower()] = item
    poetry = data.get("tool", {}).get("poetry", {}) if isinstance(data.get("tool"), dict) else {}
    if isinstance(poetry, dict):
        for section in ("dependencies", "dev-dependencies"):
            value = poetry.get(section)
            if isinstance(value, dict):
                for k, v in value.items():
                    deps[str(k).lower()] = str(v)
    return deps


def _pyproject_test_config_changed(before: str | None, after: str | None) -> bool:
    def pytest_table(text: str | None) -> object:
        if not text:
            return None
        try:
            data = tomllib.loads(text)
        except (tomllib.TOMLDecodeError, ValueError):
            return None
        tool = data.get("tool", {})
        return tool.get("pytest") if isinstance(tool, dict) else None

    return pytest_table(before) != pytest_table(after)


# --- the gate -------------------------------------------------------------


def check_integrity(
    workdir: Path,
    base: str,
    runner: Runner,
    env: Mapping[str, str],
    *,
    dependencies_requested: Sequence[str] = (),
    new_project: bool = False,
) -> GateCheck:
    """Produce the ``integrity`` gate check for ``base..HEAD`` of ``workdir``.

    ``new_project`` (a run that started from an empty project, §23.17): the Builder
    declares dependencies in the manifests itself, so manifest dependency changes,
    package.json scripts and pyproject pytest config are allowed, but every added or
    changed dependency must be a plain registry name and version (no URL, VCS, path,
    alias or option), the same rule ``request_dependency`` applies (§10.5)."""
    allowed_pkgs = {name.lower() for name in dependencies_requested}
    violations: list[Finding] = []

    def add(rule: str, path: str, message: str) -> None:
        violations.append(Finding(rule=rule, file=path, message=message))

    changes = name_status(workdir, base, env)
    diff = unified_diff0(workdir, base, env)

    for change in changes:
        path = change.path
        rel = PurePosixPath(path)

        # Always-deny paths (§10.1): CI, workflows, test config, snapshots, lockfiles.
        reason = deny_write_reason(rel)
        if reason:
            if _is_lockfile_reason(reason) and allowed_pkgs:
                pass  # orchestrator recorded an install that touched this lockfile
            elif new_project and change.status == "A" and "test-runner configuration" in reason:
                pass  # a new project creates its own test config; an existing one stays locked (§23.49)
            else:
                add("protected_path", path, reason)

        # Deleted test files, test files renamed out of the test set, and removed
        # lines in surviving test files. ``was_test`` tracks whether the file was a
        # test *at base* (the old path for a rename), so renaming a test to a
        # non-test name — which silently drops it from collection — counts as a
        # deletion, and renaming a non-test file into a test name does not look
        # like "lines removed from a test".
        was_test = is_test_file(change.old_path, runner) if change.old_path else is_test_file(path, runner)
        now_test = is_test_file(path, runner)
        if change.status == "D" and now_test:
            add("deleted_test_file", path, "a test file was deleted")
        elif change.status in ("R", "C") and was_test and not now_test:
            add("deleted_test_file", path,
                f"a test file was renamed out of the test set (was {change.old_path})")
        elif now_test and was_test and change.status in ("M", "R", "C"):
            removed = diff.get(path, DiffFile(path)).removed
            if removed:
                add("removed_test_line", path,
                    f"{len(removed)} line(s) removed from a test that existed at baseline")

    # Added skip markers, in any changed file.
    for dfile in diff.values():
        for line in dfile.added:
            if _SKIP_MARKER_RE.search(line):
                add("skip_marker", dfile.path, f"added skip marker: {line.strip()[:120]}")
                break

    _check_manifests(workdir, base, env, changes, allowed_pkgs, add, new_project)

    return GateCheck(name="integrity", passed=not violations, violations=violations)


_LOCKFILE_REASON = "changed only by the orchestrator"


def _is_lockfile_reason(reason: str) -> bool:
    return _LOCKFILE_REASON in reason


# Scripts a Builder may never add: npm runs lifecycle hooks by itself (install, test,
# publish …), and test/lint/build scripts decide what the gate checks (§11.3, §23.48).
_PROTECTED_SCRIPT = re.compile(
    r"^(?:pre|post)?(?:test|lint|build|install|uninstall|prepare|prepublish|publish|pack|ci|start|restart|stop|"
    r"version|shrinkwrap|dependencies)(?:$|[:._-])", re.IGNORECASE)


def script_changes(before: object, after: object) -> list[str]:
    """Problems in a package.json ``scripts`` change: any existing script changed or
    removed, or a protected (lifecycle/test/lint/build) script added. Adding another
    script (e.g. ``seed``, ``migrate:make``) is allowed."""
    b = before if isinstance(before, dict) else {}
    a = after if isinstance(after, dict) else {}
    if not isinstance(after, (dict, type(None))):
        return ["the scripts section of package.json is not an object"]
    problems = [f"script {k!r} changed or removed" for k in b if a.get(k) != b[k]]
    problems += [f"script {k!r} added (lifecycle, test, lint and build scripts are protected)"
                 for k in a if k not in b and _PROTECTED_SCRIPT.match(str(k))]
    return problems


def _check_manifests(workdir, base, env, changes, allowed_pkgs, add, new_project: bool = False) -> None:
    """Section-level manifest rules that a path check can't see (§11.3)."""
    present = {c.path for c in changes if c.status in ("A", "M", "R", "C")}
    for path in present:
        name = PurePosixPath(path).name
        head = _read_head(workdir, path)
        before = file_at_base(workdir, base, path, env)
        if before is None and change_renamed(changes, path):
            before = file_at_base(workdir, base, change_renamed(changes, path), env)

        if re.match(r"requirements.*\.txt$", name) and _requirement_options(before) != _requirement_options(head):
            # -r/-e/--index-url lines fetch from elsewhere; never the Builder's call.
            add("dependency_change", path, "option lines (-r, -e, --index-url, …) in a requirements file changed")
        if new_project:
            if name in ("package.json", "pyproject.toml") or re.match(r"requirements.*\.txt$", name):
                for problem in manifest_spec_problems(path, head, changed_from=before):
                    add("dependency_spec", path, problem)
            continue  # new project: plain declarations, scripts and test config are the Builder's job

        if name == "package.json":
            b, a = _load_json(before), _load_json(head)
            for problem in script_changes(b.get("scripts"), a.get("scripts")):
                add("package_scripts", path, problem)
            _flag_dep_changes(path, _js_dep_map(b), _js_dep_map(a), allowed_pkgs, add)
        elif re.match(r"requirements.*\.txt$", name):
            _flag_dep_changes(path, _requirements_map(before), _requirements_map(head), allowed_pkgs, add)
        elif name == "pyproject.toml":
            _flag_dep_changes(path, _pyproject_deps(before), _pyproject_deps(head), allowed_pkgs, add)
            if _pyproject_test_config_changed(before, head):
                add("test_config", path, "pytest configuration in pyproject.toml changed")
        elif name == "pom.xml":
            _flag_pom_or_gradle(path, before, head, allowed_pkgs, add)
        elif re.match(r"build\.gradle(\.kts)?$", name):
            _flag_pom_or_gradle(path, before, head, allowed_pkgs, add)


# --- plain dependency specs (new-project runs, §23.17) ----------------------

_NPM_NAME_RE = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
_PY_NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")
_PY_OP = r"(?:===|==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_-]+"
_PY_REQ_RE = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?"  # name
    r"(?:\[[A-Za-z0-9._,\s-]+\])?\s*"  # [extras]
    rf"(?:{_PY_OP}\s*(?:,\s*{_PY_OP}\s*)*)?"  # version specifiers
    r"(?:;[^@/\\]*)?$"  # environment marker (no URL or path)
)
_JS_VERSION_RE = re.compile(r"^[0-9A-Za-z.*^~<>=|+\s-]{1,100}$")  # ranges; no ':' '/' (URL, git, file:, npm: alias)


def plain_python_spec(spec: str) -> bool:
    spec = spec.strip()
    return "://" not in spec and "@" not in spec and bool(_PY_REQ_RE.match(spec))


def plain_js_spec(name: str, version: str) -> bool:
    return bool(_NPM_NAME_RE.fullmatch(name)) and bool(_JS_VERSION_RE.fullmatch(version)) \
        and not version.strip().startswith(".")


def _requirement_options(text: str | None) -> set[str]:
    return {line.split("#", 1)[0].strip() for line in (text or "").splitlines()
            if line.strip().startswith("-")}


def _poetry_spec_plain(name: str, value: str) -> bool:
    low = value.lower()
    if any(word in low for word in ("git", "url", "path", "source", "://")):
        return False
    return name.lower() == "python" or bool(_PY_NAME_RE.fullmatch(name))


def manifest_spec_problems(path: str, text: str | None, *, changed_from: str | None | bool = False) -> list[str]:
    """Dependencies in a manifest that are not a plain registry name and version.
    With ``changed_from`` (the file's earlier text, or None for a new file) only
    added or changed entries are checked; without it, every entry is."""
    name = PurePosixPath(path).name
    problems: list[str] = []
    check_all = changed_from is False
    before = None if check_all else changed_from

    def changed(now: dict[str, str], then: dict[str, str]) -> list[str]:
        return sorted(now) if check_all else sorted(k for k in now if now.get(k) != then.get(k))

    if re.match(r"requirements.*\.txt$", name):
        for opt in sorted(_requirement_options(text) - (set() if check_all else _requirement_options(before))):
            problems.append(f"option line not allowed: {opt[:120]}")
        now, then = _requirements_map(text), _requirements_map(before)  # type: ignore[arg-type]
        problems += [f"not a plain package and version: {now[k][:120]}" for k in changed(now, then)
                     if not plain_python_spec(now[k])]
    elif name == "package.json":
        now, then = _js_dep_map(_load_json(text)), _js_dep_map(_load_json(before))  # type: ignore[arg-type]
        problems += [f"not a plain package and version: {k}: {now[k][:120]}" for k in changed(now, then)
                     if not plain_js_spec(k, now[k])]
    elif name == "pyproject.toml":
        now, then = _pyproject_deps(text), _pyproject_deps(before)  # type: ignore[arg-type]
        for key in changed(now, then):
            spec = now[key]
            ok = plain_python_spec(spec) if not _is_poetry_style(spec) else _poetry_spec_plain(key, spec)
            if not ok:
                problems.append(f"not a plain package and version: {spec[:120]}")
    return problems


def _is_poetry_style(spec: str) -> bool:
    """A poetry value (``^1.2``, ``*``, a table) rather than a PEP 508 string."""
    s = spec.strip()
    return s.startswith(("{", "^", "~", "*")) or bool(re.match(r"^[0-9]", s))


def change_renamed(changes, path: str) -> str | None:
    for c in changes:
        if c.path == path and c.old_path:
            return c.old_path
    return None


def _read_head(workdir: Path, path: str) -> str | None:
    file = Path(workdir) / path
    try:
        return file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _flag_dep_changes(path, before: dict, after: dict, allowed_pkgs: set, add) -> None:
    changed = _changed_keys(before, after)
    disallowed = sorted(name for name in changed if name.lower() not in allowed_pkgs)
    if disallowed:
        add("dependency_change", path,
            f"manifest dependencies changed outside request_dependency: {', '.join(disallowed)}")


# pom.xml <dependencies> / surefire, and Gradle dependency/test blocks: a
# best-effort line heuristic (the structured parse is JS/Python only).
_POM_DEP_RE = re.compile(r"<(?:artifactId|groupId|dependency)\b")
_POM_TESTCFG_RE = re.compile(r"maven-(?:surefire|failsafe)-plugin")
_GRADLE_DEP_RE = re.compile(r"\b(?:implementation|api|testImplementation|testRuntimeOnly|"
                            r"runtimeOnly|compileOnly|annotationProcessor)\s*[('\"]")
_GRADLE_TESTCFG_RE = re.compile(r"\b(?:useJUnitPlatform|useJUnit|maxParallelForks)\b|\btest\s*\{")


def _flag_pom_or_gradle(path, before: str | None, after: str | None, allowed_pkgs: set, add) -> None:
    added, removed = _line_delta(before or "", after or "")
    changed_lines = added | removed
    is_pom = PurePosixPath(path).name == "pom.xml"
    dep_re = _POM_DEP_RE if is_pom else _GRADLE_DEP_RE
    cfg_re = _POM_TESTCFG_RE if is_pom else _GRADLE_TESTCFG_RE
    if any(dep_re.search(line) for line in changed_lines) and not allowed_pkgs:
        add("dependency_change", path, "dependency declarations changed in the build file")
    if any(cfg_re.search(line) for line in changed_lines):
        add("test_config", path, "test-runner configuration changed in the build file")


def _line_delta(before: str, after: str) -> tuple[set[str], set[str]]:
    b = before.splitlines()
    a = after.splitlines()
    added = set(a) - set(b)
    removed = set(b) - set(a)
    return added, removed
