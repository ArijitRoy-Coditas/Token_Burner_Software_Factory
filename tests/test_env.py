"""Subprocess environment (SPEC §10.3, §21 test_env.py)."""

import re
import sys
from pathlib import Path

from factory.sandbox.commands import execute
from factory.sandbox.env import CACHE_DIRS, scrubbed_env

SOURCE = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/operator",
    "LANG": "C.UTF-8",
    "FACTORY_MAIN_KEY": "sk-main-secret-value-123",
    "FACTORY_GH_TOKEN": "ghp_secret",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "SOME_PASSWORD": "pw",
    "JAVA_HOME": "/opt/java",
    "EDITOR": "vim",
}


def test_env_is_an_allowlist(tmp_path: Path) -> None:
    env = scrubbed_env(tmp_path / "sandbox_home", source=SOURCE)
    assert not [k for k in env if re.search(r"_(KEY|TOKEN|SECRET|PASSWORD)$", k)]
    assert "sk-main-secret-value-123" not in env.values()
    assert env["HOME"] == str(tmp_path / "sandbox_home") and (tmp_path / "sandbox_home").is_dir()
    assert env["TERM"] == "dumb" and env["CI"] == "true"
    assert env["PATH"] == "/usr/bin:/bin" and env["JAVA_HOME"] == "/opt/java"
    assert "EDITOR" not in env and "GOPATH" not in env


def test_extra_adapter_variables(tmp_path: Path) -> None:
    env = scrubbed_env(tmp_path, extra={"JEST_JUNIT_OUTPUT_DIR": ".factory"}, source=SOURCE)
    assert env["JEST_JUNIT_OUTPUT_DIR"] == ".factory"


def test_subprocess_sees_no_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_MAIN_KEY", "sk-live-secret-abcdef")
    monkeypatch.setenv("FACTORY_GH_TOKEN", "ghp_live_secret")
    env = scrubbed_env(tmp_path / "home")
    script = "import os; print(sorted(os.environ))"
    result = execute(f"{sys.executable} -c '{script}'", tmp_path, env, timeout=30)
    assert result.ok
    assert "FACTORY_MAIN_KEY" not in result.output and "FACTORY_GH_TOKEN" not in result.output


def test_execute_never_uses_a_shell(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    result = execute(f"echo hi; touch {marker}", tmp_path, {"PATH": "/usr/bin:/bin"}, timeout=10)
    assert result.ok and "hi; touch" in result.output
    assert not marker.exists()


def test_execute_reports_missing_command_and_timeout(tmp_path: Path) -> None:
    missing = execute("definitely-not-a-binary-xyz", tmp_path, {"PATH": "/usr/bin:/bin"}, timeout=10)
    assert missing.exit_code is None and "command not found" in (missing.error or "")
    slow = execute(f"{sys.executable} -c 'import time; time.sleep(30)'", tmp_path, {}, timeout=0.5)
    assert slow.timed_out and not slow.ok


def test_execute_keeps_the_tail(tmp_path: Path) -> None:
    result = execute(f"{sys.executable} -c 'print(*range(50), sep=chr(10))'", tmp_path, {}, timeout=30, max_lines=3)
    assert result.output.splitlines() == ["47", "48", "49"]


def test_package_caches_are_shared_under_caches_dir(tmp_path: Path) -> None:
    caches = tmp_path / "home" / "caches"
    env = scrubbed_env(tmp_path / "sandbox_home", source=SOURCE, caches=caches)
    assert caches.is_dir()
    for name in CACHE_DIRS:
        assert Path(env[name]).parent in (caches, caches / "go"), name
    assert env["npm_config_cache"] == str(caches / "npm") and env["UV_CACHE_DIR"] == str(caches / "uv")
    assert env["MAVEN_OPTS"] == f"-Dmaven.repo.local={caches / 'maven'}"
    assert env["POETRY_VIRTUALENVS_IN_PROJECT"] == "true"
    assert "sk-main-secret-value-123" not in env.values()


def test_workdir_tools_come_first_on_path(tmp_path: Path) -> None:
    work = tmp_path / "wt"
    (work / ".venv" / "bin").mkdir(parents=True)
    (work / "node_modules" / ".bin").mkdir(parents=True)
    (work / "src").mkdir()
    env = scrubbed_env(tmp_path / "home", source=SOURCE, workdir=work)
    assert env["PATH"].split(":") == [str(work / ".venv" / "bin"), str(work / "node_modules" / ".bin"), "/usr/bin", "/bin"]
    assert env["VIRTUAL_ENV"] == str(work / ".venv")
    assert env["PYTHONPATH"] == f"{work / 'src'}:{work}"  # worktree code wins over an editable install


def test_workdir_without_installs_changes_nothing(tmp_path: Path) -> None:
    (tmp_path / "wt").mkdir()
    env = scrubbed_env(tmp_path / "home", source=SOURCE, workdir=tmp_path / "wt")
    assert env["PATH"] == "/usr/bin:/bin" and "VIRTUAL_ENV" not in env and "PYTHONPATH" not in env


def test_python_project_without_venv_can_import_itself(tmp_path: Path) -> None:
    """lumen482/sysguard: no dependencies, so no install and no .venv; its tests
    import the package from the repo root (live run 20261212-081031, §23.41)."""
    work = tmp_path / "wt"
    work.mkdir()
    (work / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    env = scrubbed_env(tmp_path / "home", source=SOURCE, workdir=work)
    assert env["PYTHONPATH"] == str(work)
    assert env["PATH"] == "/usr/bin:/bin" and "VIRTUAL_ENV" not in env


def test_python_project_tests_import_the_package(tmp_path: Path) -> None:
    import subprocess
    import sys

    work = tmp_path / "wt"
    (work / "pkg").mkdir(parents=True)
    (work / "tests").mkdir()
    (work / "setup.cfg").write_text("[metadata]\nname = pkg\n")
    (work / "pkg" / "__init__.py").write_text("VALUE = 1\n")
    (work / "tests" / "test_pkg.py").write_text("from pkg import VALUE\n\ndef test_value():\n    assert VALUE == 1\n")
    env = scrubbed_env(tmp_path / "home", source=SOURCE, workdir=work)
    proc = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "--rootdir", str(work), str(work / "tests")],
                          cwd=tmp_path, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
