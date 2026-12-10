"""Test runner adapters (SPEC §11.6): detection and commands.

M1 holds only what `factory doctor --repo` needs (AC-1.5): detect the runner,
build and install commands by heuristics, with no agent. JUnit parsing and the
gate runners come in M3.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from factory.models import Runner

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


def detect_install(repo: Path) -> list[str]:
    """Commands that install a fresh clone's dependencies into ``node_modules``
    and ``.venv``, run in order. Empty when nothing needs installing (Maven,
    Gradle and Go fetch dependencies during the build)."""
    repo = Path(repo)
    return _js_install(repo) + _py_install(repo)


def detect(repo: Path) -> Detected:
    return Detected(RUNNERS[detect_runner(repo)], detect_build(repo), tuple(detect_install(repo)))
