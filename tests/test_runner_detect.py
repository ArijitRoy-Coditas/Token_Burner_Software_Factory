"""Runner and build detection by heuristics (SPEC §11.6, AC-1.5)."""

import json
import shlex
from pathlib import Path

import pytest

from factory.gates.runner import RUNNERS, detect, detect_build, detect_install, detect_runner


def _write(repo: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    return repo


@pytest.mark.parametrize("files,runner", [
    ({"pyproject.toml": "[project.optional-dependencies]\ndev = ['pytest>=8']"}, "pytest"),
    ({"requirements-dev.txt": "pytest==8.0\n"}, "pytest"),
    ({"tests/conftest.py": ""}, "pytest"),
    ({"package.json": json.dumps({"devDependencies": {"jest": "^29"}})}, "jest"),
    ({"package.json": json.dumps({"devDependencies": {"vitest": "^1"}})}, "vitest"),
    ({"pom.xml": "<project/>"}, "maven"),
    ({"build.gradle.kts": ""}, "gradle"),
    ({"go.mod": "module x"}, "go"),
    ({"README.md": "hi"}, "generic"),
    ({"package.json": "{not json"}, "generic"),
    ({"requirements.txt": "mypytestlib\nflask\n"}, "generic"),
])
def test_detect_runner(tmp_path: Path, files: dict[str, str], runner: str) -> None:
    assert detect_runner(_write(tmp_path, files)) == runner


@pytest.mark.parametrize("files,build", [
    ({"package.json": json.dumps({"scripts": {"build": "tsc"}})}, "npm run build"),
    ({"package.json": json.dumps({"scripts": {"build": "tsc"}}), "yarn.lock": ""}, "yarn run build"),
    ({"package.json": json.dumps({"scripts": {"build": "tsc"}}), "pnpm-lock.yaml": ""}, "pnpm run build"),
    ({"package.json": json.dumps({"scripts": {"test": "jest"}})}, None),
    ({"pom.xml": "<project/>"}, "mvn -q -B -DskipTests compile"),
    ({"build.gradle": "", "gradlew": ""}, "./gradlew assemble --console=plain"),
    ({"go.mod": "module x"}, "go build ./..."),
    ({"pyproject.toml": ""}, None),
])
def test_detect_build(tmp_path: Path, files: dict[str, str], build: str | None) -> None:
    assert detect_build(_write(tmp_path, files)) == build


def test_runner_commands_match_spec_table() -> None:
    assert RUNNERS["pytest"].test == "pytest -q --junitxml=.factory/junit.xml"
    assert RUNNERS["jest"].env == {"JEST_JUNIT_OUTPUT_DIR": ".factory"}
    assert RUNNERS["go"].test == "go test ./... -json"
    assert RUNNERS["generic"].test is None
    for adapter in RUNNERS.values():
        assert adapter.test_single is None or "{path}" in adapter.test_single


def test_detect_combines(tmp_path: Path) -> None:
    detected = detect(_write(tmp_path, {"go.mod": "module x"}))
    assert detected.runner == "go" and detected.build == "go build ./..."


PIP = ".venv/bin/python -m pip install --disable-pip-version-check -q"


@pytest.mark.parametrize("files,install", [
    ({"package.json": "{}", "pnpm-lock.yaml": "", "package-lock.json": ""}, ["pnpm install --frozen-lockfile"]),
    ({"package.json": "{}", "yarn.lock": ""}, ["yarn install --frozen-lockfile"]),
    ({"package.json": "{}", "bun.lockb": ""}, ["bun install --frozen-lockfile"]),
    ({"package.json": "{}", "package-lock.json": ""}, ["npm ci --no-audit --no-fund"]),
    ({"package.json": "{}"}, ["npm install --no-package-lock --no-audit --no-fund"]),
    ({"package-lock.json": ""}, []),  # a lockfile without package.json is not a JS project
    ({"pyproject.toml": "", "uv.lock": "", "requirements.txt": ""}, ["uv sync --frozen --all-extras"]),
    ({"pyproject.toml": "", "poetry.lock": ""}, ["poetry install --no-interaction --all-extras"]),
    ({"Pipfile": "", "Pipfile.lock": ""}, ["pipenv install --dev --deploy"]),
    ({"requirements.txt": "", "requirements-dev.txt": ""},
     ["python3 -m venv .venv", f"{PIP} -r requirements-dev.txt -r requirements.txt"]),
    ({"pyproject.toml": "[project]\nname='x'"}, []),  # no lockfile, no requirements, no dependencies: nothing
    ({"pyproject.toml": "[project]\nname='x'\ndependencies = []\n[dependency-groups]\ndev = []"}, []),
    ({"pyproject.toml": "this is not = = toml"}, []),
    # pyproject.toml only: its dependencies, every extra and every PEP 735 group, each quoted for shlex.split
    ({"pyproject.toml": "[project]\nname='x'\ndependencies = ['fastapi>=0.110', 'sqlalchemy']\n"
                        "[project.optional-dependencies]\ntest = ['pytest>=8', 'httpx']\n"
                        "[dependency-groups]\ndev = ['ruff', {include-group = 'test'}, 'httpx']"},
     ["python3 -m venv .venv", f"{PIP} 'fastapi>=0.110' sqlalchemy 'pytest>=8' httpx ruff"]),
    # requirements files and pyproject dependencies go into one pip resolve
    ({"requirements.txt": "flask\n", "pyproject.toml": "[project]\ndependencies = [\"tomli; python_version < '3.11'\"]"},
     ["python3 -m venv .venv", f"{PIP} -r requirements.txt 'tomli; python_version < '\"'\"'3.11'\"'\"''"]),
    ({"pyproject.toml": "[project]\ndependencies = ['fastapi']", "uv.lock": ""}, ["uv sync --frozen --all-extras"]),
    # poetry tables are not PEP 508: not passed to pip
    ({"pyproject.toml": "[tool.poetry.dependencies]\npython = '^3.11'\nfastapi = '^0.110'"}, []),
    ({"pom.xml": "<project/>"}, []),
    ({"go.mod": "module x"}, []),
    ({"build.gradle": ""}, []),
])
def test_detect_install(tmp_path: Path, files: dict[str, str], install: list[str]) -> None:
    assert detect_install(_write(tmp_path, files)) == install


def test_pyproject_install_command_splits_back_to_the_specs(tmp_path: Path) -> None:
    """Commands run via shlex.split, never a shell: every spec must come back as one argument."""
    specs = ["fastapi[standard]>=0.110,<1", "tomli; python_version < '3.11'", 'pywin32; sys_platform == "win32"']
    repo = _write(tmp_path, {"pyproject.toml": "[project]\ndependencies = " + json.dumps(specs)})
    argv = shlex.split(detect_install(repo)[-1])
    assert argv[:6] == [".venv/bin/python", "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    assert argv[6:] == specs


def test_pyproject_only_project_gets_pytest_and_an_install(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"pyproject.toml": "[project]\nname='todo'\ndependencies=['fastapi']\n"
                                               "[dependency-groups]\ndev=['pytest']"})
    detected = detect(repo)
    assert detected.runner == "pytest" and detected.install[0] == "python3 -m venv .venv"


def test_detect_install_full_stack_repo(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"package.json": "{}", "package-lock.json": "", "uv.lock": ""})
    assert detect(repo).install == ("npm ci --no-audit --no-fund", "uv sync --frozen --all-extras")
