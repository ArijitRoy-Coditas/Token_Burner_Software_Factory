"""Integrity gate (SPEC §11.3, §21): the diff must not weaken or disable tests,
or touch CI/test config/lockfiles/dependencies."""

import json
import os
from pathlib import Path

import pytest

from factory.gates.integrity import check_integrity, is_test_file
from tests import gitfix

ENV = dict(os.environ)

TEST_FILE = "tests/test_math.py"
TEST_SRC = (
    "def test_add():\n"
    "    assert 1 + 1 == 2\n"
    "    assert 2 + 2 == 4\n"
)


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    base = gitfix.init_repo(repo, files)
    return repo, base


def _rules(repo: Path, base: str, runner: str = "pytest", **kw) -> set[str]:
    check = check_integrity(repo, base, runner, ENV, **kw)
    return {v.rule for v in check.violations}


def test_removed_test_line_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC})
    gitfix.write(repo, {TEST_FILE: "def test_add():\n    assert 1 + 1 == 2\n"})  # dropped an assertion
    gitfix.commit(repo)
    check = check_integrity(repo, base, "pytest", ENV)
    assert not check.passed
    assert "removed_test_line" in {v.rule for v in check.violations}


def test_added_skip_marker_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC})
    gitfix.write(repo, {TEST_FILE: "import pytest\n\n@pytest.mark.skip\n" + TEST_SRC})
    gitfix.commit(repo)
    assert "skip_marker" in _rules(repo, base)


def test_deleted_test_file_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC, "app.py": "x = 1\n"})
    gitfix.commit(repo, delete=[TEST_FILE])
    rules = _rules(repo, base)
    assert "deleted_test_file" in rules


def test_ci_file_change_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {".github/workflows/ci.yml": "on: push\n", "app.py": "x=1\n"})
    gitfix.write(repo, {".github/workflows/ci.yml": "on: pull_request\n"})
    gitfix.commit(repo)
    assert "protected_path" in _rules(repo, base)


def test_lockfile_change_is_a_violation_unless_requested(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"package-lock.json": '{"v": 1}\n', "app.js": "1\n"})
    gitfix.write(repo, {"package-lock.json": '{"v": 2}\n'})
    gitfix.commit(repo)
    assert "protected_path" in _rules(repo, base, runner="jest")
    # The orchestrator installed something, so the lockfile change is allowed.
    assert "protected_path" not in _rules(repo, base, runner="jest", dependencies_requested=["left-pad"])


def test_test_runner_config_change_is_a_violation(tmp_path: Path) -> None:
    # "edit jest.config to ignore a test" (BUILD_PLAN M3 check-it-yourself).
    repo, base = _repo(tmp_path, {"jest.config.js": "module.exports = {}\n", "app.js": "1\n"})
    gitfix.write(repo, {"jest.config.js": "module.exports = {testPathIgnorePatterns: ['x']}\n"})
    gitfix.commit(repo)
    assert "protected_path" in _rules(repo, base, runner="jest")


def test_pyproject_pytest_config_change_is_a_violation(tmp_path: Path) -> None:
    before = "[project]\nname = 'x'\n"
    repo, base = _repo(tmp_path, {"pyproject.toml": before, "app.py": "x=1\n"})
    gitfix.write(repo, {"pyproject.toml": before + "\n[tool.pytest.ini_options]\naddopts = '-k nothing'\n"})
    gitfix.commit(repo)
    assert "test_config" in _rules(repo, base)


def test_jest_skip_marker_is_a_violation(tmp_path: Path) -> None:
    src = "describe('math', () => {\n  it('adds', () => { expect(1+1).toBe(2) })\n})\n"
    repo, base = _repo(tmp_path, {"src/math.test.ts": src})
    gitfix.write(repo, {"src/math.test.ts": src.replace("it('adds'", "it.skip('adds'")})
    gitfix.commit(repo)
    assert "skip_marker" in _rules(repo, base, runner="jest")


def test_snapshot_change_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"__snapshots__/a.snap": "old\n", "app.js": "1\n"})
    gitfix.write(repo, {"__snapshots__/a.snap": "new\n"})
    gitfix.commit(repo)
    assert "protected_path" in _rules(repo, base, runner="jest")


def test_package_scripts_change_is_a_violation(tmp_path: Path) -> None:
    pkg = {"scripts": {"test": "jest"}, "dependencies": {"react": "^18"}}
    repo, base = _repo(tmp_path, {"package.json": json.dumps(pkg)})
    pkg["scripts"]["test"] = "jest --passWithNoTests"  # weakening the test script
    gitfix.write(repo, {"package.json": json.dumps(pkg)})
    gitfix.commit(repo)
    assert "package_scripts" in _rules(repo, base, runner="jest")


def test_package_dependency_change_needs_a_request(tmp_path: Path) -> None:
    pkg = {"scripts": {"test": "jest"}, "dependencies": {"react": "^18"}}
    repo, base = _repo(tmp_path, {"package.json": json.dumps(pkg)})
    pkg["dependencies"]["left-pad"] = "^1.3.0"
    gitfix.write(repo, {"package.json": json.dumps(pkg)})
    gitfix.commit(repo)
    assert "dependency_change" in _rules(repo, base, runner="jest")
    assert "dependency_change" not in _rules(repo, base, runner="jest", dependencies_requested=["left-pad"])


def test_requirements_dependency_change_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"requirements.txt": "flask==3.0\n", "app.py": "x=1\n"})
    gitfix.write(repo, {"requirements.txt": "flask==3.0\nrequests==2.31\n"})
    gitfix.commit(repo)
    rules = _rules(repo, base)
    assert "dependency_change" in rules
    assert "dependency_change" not in _rules(repo, base, dependencies_requested=["requests"])


@pytest.mark.parametrize("before,after", [
    ("[project]\nname='a'\ndependencies=['flask']\n", "[project]\nname='a'\ndependencies=['flask', 'requests']\n"),
    ("[project]\nname='a'\n[dependency-groups]\ndev=['pytest']\n",
     "[project]\nname='a'\n[dependency-groups]\ndev=['pytest', 'requests']\n"),  # PEP 735 groups are installed too
])
def test_pyproject_dependency_change_needs_a_request(tmp_path: Path, before: str, after: str) -> None:
    repo, base = _repo(tmp_path, {"pyproject.toml": before, "app.py": "x=1\n"})
    gitfix.write(repo, {"pyproject.toml": after})
    gitfix.commit(repo)
    assert "dependency_change" in _rules(repo, base)
    assert "dependency_change" not in _rules(repo, base, dependencies_requested=["requests"])


def test_renaming_a_test_file_out_of_the_test_set_is_a_violation(tmp_path: Path) -> None:
    # Renaming test_foo.py -> foo_disabled.py drops it from pytest collection as
    # surely as deleting it; git reports a rename, so the deleted-file check must
    # still fire (otherwise a whole test file can be silently disabled).
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC, "app.py": "x=1\n"})
    gitfix.git(repo, "mv", TEST_FILE, "tests/math_disabled.py")
    gitfix.commit(repo)
    check = check_integrity(repo, base, "pytest", ENV)
    assert not check.passed
    assert "deleted_test_file" in {v.rule for v in check.violations}


def test_renaming_a_test_file_to_another_test_name_is_allowed(tmp_path: Path) -> None:
    # Moving one test file to another valid test name keeps it collected: allowed.
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC, "app.py": "x=1\n"})
    gitfix.git(repo, "mv", TEST_FILE, "tests/test_maths.py")
    gitfix.commit(repo)
    assert "deleted_test_file" not in _rules(repo, base)
    assert "removed_test_line" not in _rules(repo, base)


def test_renaming_a_nontest_file_into_a_test_name_is_not_a_removed_line(tmp_path: Path) -> None:
    # Renaming app.py -> test_app.py with edits must not be read as "lines removed
    # from a test that existed at baseline": the file was not a test at base.
    repo, base = _repo(tmp_path, {"app.py": "A = 1\nB = 2\n"})
    gitfix.git(repo, "mv", "app.py", "tests/test_app.py")
    gitfix.write(repo, {"tests/test_app.py": "def test_app():\n    assert True\n"})
    gitfix.commit(repo)
    assert "removed_test_line" not in _rules(repo, base)


def test_module_level_pytestmark_skip_is_a_violation(tmp_path: Path) -> None:
    # Disabling a whole module with ``pytestmark = pytest.mark.skip`` (no decorator)
    # must be caught like a per-test ``@pytest.mark.skip``.
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC})
    gitfix.write(repo, {TEST_FILE: "import pytest\npytestmark = pytest.mark.skip\n\n" + TEST_SRC})
    gitfix.commit(repo)
    assert "skip_marker" in _rules(repo, base)


def test_skipif_decorator_is_a_violation(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC})
    gitfix.write(repo, {TEST_FILE: "import pytest\n\n@pytest.mark.skipif(True, reason='x')\n" + TEST_SRC})
    gitfix.commit(repo)
    assert "skip_marker" in _rules(repo, base)


def test_ci_change_stays_blocked_even_when_a_dependency_was_requested(tmp_path: Path) -> None:
    # The lockfile/manifest exemption must not leak to other always-deny paths:
    # a recorded install never licenses editing a CI workflow.
    repo, base = _repo(tmp_path, {".github/workflows/ci.yml": "on: push\n", "app.py": "x=1\n"})
    gitfix.write(repo, {".github/workflows/ci.yml": "on: pull_request\n"})
    gitfix.commit(repo)
    assert "protected_path" in _rules(repo, base, dependencies_requested=["left-pad"])


def test_clean_source_change_passes(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"app.py": "def f():\n    return 1\n", TEST_FILE: TEST_SRC})
    gitfix.write(repo, {"app.py": "def f():\n    return 2\n", "tests/test_more.py": "def test_x():\n    assert True\n"})
    gitfix.commit(repo)
    check = check_integrity(repo, base, "pytest", ENV)
    assert check.passed and not check.violations


def test_adding_lines_to_a_test_is_allowed(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {TEST_FILE: TEST_SRC})
    gitfix.write(repo, {TEST_FILE: TEST_SRC + "\ndef test_mul():\n    assert 2 * 2 == 4\n"})
    gitfix.commit(repo)
    check = check_integrity(repo, base, "pytest", ENV)
    assert check.passed


@pytest.mark.parametrize("path,runner,expected", [
    ("tests/test_x.py", "pytest", True),
    ("x_test.py", "pytest", True),
    ("conftest.py", "pytest", True),
    ("src/app.py", "pytest", False),
    ("src/a.test.ts", "jest", True),
    ("src/__tests__/a.ts", "vitest", True),
    ("src/a.ts", "jest", False),
    ("pkg/thing_test.go", "go", True),
    ("src/test/java/AppTest.java", "maven", True),
])
def test_is_test_file(path: str, runner: str, expected: bool) -> None:
    assert is_test_file(path, runner) is expected
