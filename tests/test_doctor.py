"""`factory doctor` (FR-1): model pings, binaries, GitHub, repo smoke check, exit codes."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from factory.cli import app
from factory.config import FactoryConfig
from factory.gates.runner import Detected, RunnerCommands
from factory.stations import preflight
from factory.stations.preflight import Check, check_binaries, check_github, check_models, check_repo, passed
from llm_helpers import Router, make_client, make_config, ok, status

runner = CliRunner()
PY = sys.executable


def _fake_raw(tmp_path: Path, **overrides: object) -> dict:
    raw: dict = {
        "team": "t",
        "home": str(tmp_path / "home"),
        "providers": {"fake": {"type": "fake"}},
        "models": {"m": {"provider": "fake", "id": "fake-model", "context": 8000}},
        "default": {"model": "m"},
    }
    raw.update(overrides)
    return raw


def _which_all(name: str) -> str:
    return f"/usr/bin/{name}"


def _browsers(tmp_path: Path) -> Path:
    path = tmp_path / "browsers"
    (path / "chromium-1140").mkdir(parents=True)
    return path


# --- models -----------------------------------------------------------------


def test_models_pinged_and_unused_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", "main-key-123456")
    monkeypatch.setenv("TEST_SECOND_KEY", "second-key-123456")
    config = make_config(tmp_path, default={"model": "strong"})
    router = Router(main_test=[ok(content="OK")])
    with make_client(config, router) as client:
        checks = check_models(config, client)
    assert [(c.name, c.status) for c in checks] == [("model strong", "ok"), ("model other", "skip")]
    assert router.hosts() == ["main.test"]


def test_failing_model_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", "main-key-123456")
    monkeypatch.setenv("TEST_SECOND_KEY", "second-key-123456")
    config = make_config(tmp_path)
    router = Router(main_test=[ok(content="OK")], second_test=[status(404, text="no such model")])
    with make_client(config, router) as client:
        checks = check_models(config, client)
    assert [c.status for c in checks] == ["ok", "fail"]
    assert "404" in checks[1].detail and not passed(checks)


def test_json_tool_mode_model_fails(tmp_path: Path) -> None:
    raw = _fake_raw(tmp_path)
    raw["models"]["m"]["tool_mode"] = "json"
    config = FactoryConfig.model_validate(raw)
    with make_client(config, Router()) as client:
        [check] = check_models(config, client)
    assert check.status == "fail" and "json" in check.detail


# --- binaries ---------------------------------------------------------------


def test_binaries_all_present(tmp_path: Path) -> None:
    config = FactoryConfig.model_validate(_fake_raw(tmp_path))
    checks = check_binaries(config, _which_all, _browsers(tmp_path))
    assert all(c.status == "ok" for c in checks)
    assert {c.name for c in checks} >= {"binary git", "binary rg", "binary gitleaks", "binary opencode", "playwright browsers"}


def test_missing_required_fails_and_optional_warns(tmp_path: Path) -> None:
    config = FactoryConfig.model_validate(_fake_raw(tmp_path))
    checks = {c.name: c for c in check_binaries(config, lambda n: None, tmp_path / "none")}
    assert checks["binary git"].status == "fail" and checks["binary rg"].status == "fail"
    assert checks["binary gitleaks"].status == "warn"
    assert checks["binary opencode"].status == "warn"
    assert checks["playwright browsers"].status == "warn"


def test_configured_engine_and_sandbox_make_binaries_required(tmp_path: Path) -> None:
    raw = _fake_raw(tmp_path, roles={"builder": {"engine": "opencode"}},
                    sandbox={"mode": "docker", "docker_image": "img"})
    config = FactoryConfig.model_validate(raw)
    present = {"git", "rg"}
    checks = {c.name: c for c in check_binaries(config, lambda n: n if n in present else None, _browsers(tmp_path))}
    assert checks["binary opencode"].status == "fail"
    assert checks["binary docker"].status == "fail"


def test_github_check_skips_local_and_reports_a_missing_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from factory import secrets

    for name in ("GH", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(secrets.shutil, "which", lambda name: None)  # no gh CLI either
    off = FactoryConfig.model_validate(_fake_raw(tmp_path))
    on = FactoryConfig.model_validate(_fake_raw(
        tmp_path, github={"enabled": True, "upstream": "https://github.com/o/r", "run_token_env": "GH"}))
    assert check_github(off)[0].status == "skip"
    missing = check_github(on)[0]
    assert missing.status == "fail" and "gh auth login" in missing.detail


# --- repo smoke check -------------------------------------------------------


def _git_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    for name, text in files.items():
        (path / name).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run([*git, "add", "-A"], cwd=path, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


def _use(monkeypatch: pytest.MonkeyPatch, build: str | None, test: str | None, junit: str | None = None,
         install: tuple[str, ...] = ()) -> None:
    detected = Detected(RunnerCommands("pytest", test, None, junit_glob=junit), build, install)
    monkeypatch.setattr(preflight, "detect", lambda repo: detected)


def _status(checks: list[Check]) -> dict[str, str]:
    return {c.name: c.status for c in checks}


def test_repo_smoke_runs_in_a_throwaway_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    write = f"{PY} -c \"open('built.txt','w').write('x')\""
    _use(monkeypatch, build=write, test=f"{PY} -c \"import os; assert os.path.exists('a.txt')\"")
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    assert _status(checks) == {"repo": "ok", "repo runner": "ok", "repo install": "skip",
                               "repo build": "ok", "repo tests": "ok"}
    assert not (repo / "built.txt").exists() and not (repo / ".factory").exists()  # source untouched


def test_repo_install_runs_before_build_with_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    # "install" a fake venv tool and record the cache env; the build then finds the tool on PATH
    tool = ".venv/bin/hello"
    install = (
        f"{PY} -c \"import os; os.makedirs('.venv/bin'); open('{tool}','w').write('#!/bin/sh\\necho hi\\n'); os.chmod('{tool}', 0o755)\"",
        f"{PY} -c \"import os; open('cache.txt','w').write(os.environ['npm_config_cache'])\"",
    )
    _use(monkeypatch, build="hello", test=f"{PY} -c pass", install=install)
    config = FactoryConfig.model_validate(_fake_raw(tmp_path))
    seen: dict[str, str] = {}
    real_build_check = preflight._build_check

    def spy(detected, run):  # type: ignore[no-untyped-def]
        seen["cache"] = run(f"{PY} -c \"print(open('cache.txt').read())\"").output.strip()
        return real_build_check(detected, run)

    monkeypatch.setattr(preflight, "_build_check", spy)
    checks = check_repo(config, repo)
    assert _status(checks)["repo install"] == "ok" and _status(checks)["repo build"] == "ok", checks
    assert seen["cache"] == str(config.home_path() / "caches" / "npm")


def test_repo_install_failure_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    marker = tmp_path / "second-ran"
    install = (f"{PY} -c \"raise SystemExit('no network')\"", f"touch {marker}")
    _use(monkeypatch, build=None, test=f"{PY} -c pass", install=install)
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    check = next(c for c in checks if c.name == "repo install")
    assert check.status == "fail" and "no network" in check.detail and not passed(checks)
    assert not marker.exists()  # stops at the first failing command


def test_repo_build_failure_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    _use(monkeypatch, build=f"{PY} -c \"raise SystemExit('boom')\"", test=f"{PY} -c pass")
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    build = next(c for c in checks if c.name == "repo build")
    assert build.status == "fail" and "boom" in build.detail and not passed(checks)


def test_red_baseline_with_results_only_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    red = f"{PY} -c \"open('.factory/junit.xml','w').write('<testsuite/>'); raise SystemExit(1)\""
    _use(monkeypatch, build=None, test=red, junit=".factory/junit.xml")
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    assert _status(checks)["repo build"] == "skip"
    assert _status(checks)["repo tests"] == "warn" and passed(checks)


def test_broken_test_command_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _git_repo(tmp_path / "src", {"a.txt": "a"})
    _use(monkeypatch, build=None, test="no-such-test-binary-xyz", junit=".factory/junit.xml")
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    tests = next(c for c in checks if c.name == "repo tests")
    assert tests.status == "fail" and "command not found" in tests.detail


def test_generic_repo_warns_without_test_command(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "src", {"README.md": "hi"})
    checks = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), repo)
    assert _status(checks) == {"repo": "ok", "repo runner": "warn", "repo install": "skip",
                               "repo build": "skip", "repo tests": "warn"}
    assert passed(checks)


def test_not_a_git_repo_fails(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    [check] = check_repo(FactoryConfig.model_validate(_fake_raw(tmp_path)), tmp_path / "plain")
    assert check.status == "fail"


# --- CLI --------------------------------------------------------------------


def _cli_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which=_which_all) -> Path:
    config = tmp_path / "factory.yaml"
    config.write_text(yaml.safe_dump(_fake_raw(tmp_path)))
    monkeypatch.setattr(preflight.shutil, "which", which)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(_browsers(tmp_path)))
    return config


def test_cli_doctor_passes_with_exit_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _cli_setup(tmp_path, monkeypatch)
    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "OK   model m" in result.output and "all checks passed" in result.output


def test_cli_doctor_fails_with_exit_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _cli_setup(tmp_path, monkeypatch, which=lambda n: None if n == "rg" else f"/usr/bin/{n}")
    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 2
    assert "FAIL binary rg" in result.output and "1 check(s) failed" in result.output


def test_cli_doctor_with_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _cli_setup(tmp_path, monkeypatch)
    repo = _git_repo(tmp_path / "src", {"README.md": "hi"})
    result = runner.invoke(app, ["doctor", "--config", str(config), "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "repo runner" in result.output


def test_cli_doctor_reads_the_key_from_the_secrets_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Like run and dashboard, doctor finds a key that is only in the secrets file (§23.35);
    it used to fail with 'environment variable ... is not set'."""
    import factory.cli as cli
    from factory import secrets

    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("FACTORY_TEST_DOCTOR_KEY=abc123\n", encoding="utf-8")
    monkeypatch.setattr(secrets, "DEFAULT_SECRETS_FILE", secrets_file)
    monkeypatch.delenv("FACTORY_TEST_DOCTOR_KEY", raising=False)
    monkeypatch.setattr(cli, "run_doctor", lambda cfg, client, repo: [])  # no network in tests
    config = tmp_path / "factory.yaml"
    config.write_text(yaml.safe_dump({
        "team": "t", "home": str(tmp_path / "home"),
        "providers": {"p": {"type": "openai", "base_url": "https://example.invalid/v1",
                            "api_key_env": "FACTORY_TEST_DOCTOR_KEY"}},
        "models": {"m": {"provider": "p", "id": "x/y", "context": 8000}},
        "default": {"model": "m"},
    }))
    result = runner.invoke(app, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "is not set" not in result.output and "config OK" in result.output
    secrets.clear_file_values()
