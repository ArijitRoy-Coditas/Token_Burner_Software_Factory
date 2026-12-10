"""Subprocess environment (SPEC §10.3, §21 test_env.py)."""

import re
import sys
from pathlib import Path

from factory.sandbox.commands import execute
from factory.sandbox.env import scrubbed_env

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
