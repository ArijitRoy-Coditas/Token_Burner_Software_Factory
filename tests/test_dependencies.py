"""``request_dependency`` checks (SPEC §10.5): only plain registry package names
and versions ever reach an installer, and Python installs never touch the system
Python. Attack cases: options, URLs/VCS specs, local paths and aliases."""

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.stations import dependencies
from factory.stations.dependencies import RejectedRequest, check_request, install_requested


@pytest.mark.parametrize("name", ["zod", "@tanstack/react-query", "lodash.debounce", "date-fns"])
def test_plain_npm_names_are_accepted(name: str) -> None:
    check_request("node", name, None)


@pytest.mark.parametrize("name", ["requests", "python-dateutil", "zope.interface", "PyYAML"])
def test_plain_python_names_are_accepted(name: str) -> None:
    check_request("python", name, None)


@pytest.mark.parametrize("version", ["3.23.8", "^1.2.0", "~4.0", "1.0.0-beta.1", "latest", "2.*"])
def test_plain_versions_are_accepted(version: str) -> None:
    check_request("node", "zod", version)


@pytest.mark.parametrize("ecosystem", ["node", "python"])
@pytest.mark.parametrize("name", [
    "--registry=http://evil.example",  # installer option
    "-r/etc/passwd",  # pip requirements file
    "-e",
    "git+https://evil.example/x.git",  # VCS spec
    "https://evil.example/x.tgz",  # tarball URL
    "file:../../secrets",  # local path
    "../outside",
    "/abs/path",
    "npm:evil",  # alias
    "zod evil",  # two arguments
    "zod;rm -rf /",
    "",
    "a" * 300,
])
def test_options_urls_paths_and_aliases_are_rejected(ecosystem: str, name: str) -> None:
    with pytest.raises(RejectedRequest):
        check_request(ecosystem, name, None)


@pytest.mark.parametrize("version", [
    "npm:evil@1.0.0", "github:evil/repo", "file:../x", "git+https://evil.example/x.git",
    "1.0 --registry=http://evil.example", "--pre", "1.0/../../x",
])
def test_url_alias_and_option_versions_are_rejected(version: str) -> None:
    with pytest.raises(RejectedRequest):
        check_request("node", "zod", version)


def _ctx() -> SimpleNamespace:
    limits = SimpleNamespace(command_timeout_seconds=5, tool_output_max_lines=20)
    return SimpleNamespace(config=SimpleNamespace(limits=limits))


@pytest.fixture
def no_execute(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record (instead of run) any installer command."""
    ran: list[str] = []

    def fake_execute(command, *args, **kwargs):
        ran.append(command)
        return SimpleNamespace(ok=True, output="")

    monkeypatch.setattr(dependencies, "execute", fake_execute)
    import factory.install
    monkeypatch.setattr(factory.install, "execute", fake_execute)  # installs go through run_install (§23.53)
    return ran


def test_rejected_request_never_runs_an_installer(tmp_path: Path, no_execute: list[str]) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    message, ok = install_requested(_ctx(), tmp_path, {}, "git+https://evil.example/x.git", None)
    assert not ok
    assert "refused" in message
    assert no_execute == []


def test_python_without_venv_never_installs_into_system_python(tmp_path: Path, no_execute: list[str]) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    message, ok = install_requested(_ctx(), tmp_path, {}, "requests", "2.32.3")
    assert not ok
    assert "system Python" in message
    assert no_execute == []


def test_python_with_venv_installs_into_the_venv(tmp_path: Path, no_execute: list[str]) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    _, ok = install_requested(_ctx(), tmp_path, {}, "requests", "2.32.3")
    assert ok
    assert [shlex.split(c) for c in no_execute] == [[".venv/bin/python", "-m", "pip", "install", "requests==2.32.3"]]


def test_npm_install_uses_the_plain_spec(tmp_path: Path, no_execute: list[str]) -> None:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    _, ok = install_requested(_ctx(), tmp_path, {}, "@tanstack/react-query", "^5.0.0")
    assert ok
    # execute() runs shlex.split(command): the spec stays one argument.
    assert [shlex.split(c) for c in no_execute] == [["npm", "install", "@tanstack/react-query@^5.0.0"]]
