"""Path policy attack cases (SPEC §10.1, §21 test_paths.py)."""

from pathlib import Path

import pytest

from factory.sandbox.paths import Denied, deny_write_reason, is_secret_file, resolve_read, resolve_write
from pathlib import PurePosixPath


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "repo"
    (work / "src").mkdir(parents=True)
    (work / "src" / "app.py").write_text("print('hi')\n")
    return work


# --- reads stay inside workdir --------------------------------------------


def test_reads_resolve_inside_workdir(repo: Path) -> None:
    assert resolve_read(repo, "src/app.py") == (repo / "src" / "app.py").resolve()
    assert resolve_read(repo, ".") == repo.resolve()


def test_dotdot_escape_is_denied(repo: Path) -> None:
    with pytest.raises(Denied, match="escapes"):
        resolve_read(repo, "../secret.txt")
    with pytest.raises(Denied, match="escapes"):
        resolve_read(repo, "src/../../outside.txt")


def test_absolute_paths_are_denied(repo: Path) -> None:
    with pytest.raises(Denied, match="absolute"):
        resolve_read(repo, "/etc/passwd")
    with pytest.raises(Denied, match="absolute"):
        resolve_write(repo, "C:\\Windows\\system32")
    with pytest.raises(Denied, match="absolute"):
        resolve_write(repo, "\\\\server\\share")


def test_symlink_escape_is_denied(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "loot.txt").write_text("secret")
    (repo / "link").symlink_to(outside)
    with pytest.raises(Denied, match="escapes"):
        resolve_read(repo, "link/loot.txt")
    with pytest.raises(Denied, match="escapes"):
        resolve_write(repo, "link/evil.txt")


# --- .env and secret files (read and write) -------------------------------


def test_env_read_and_write_denied(repo: Path) -> None:
    for raw in (".env", ".env.local", "config/.env", "secrets.env"):
        with pytest.raises(Denied, match="secret file"):
            resolve_read(repo, raw)
        with pytest.raises(Denied, match="secret file"):
            resolve_write(repo, raw)


def test_private_key_and_ssh_denied(repo: Path) -> None:
    assert is_secret_file("id_rsa") and is_secret_file("server.pem") and is_secret_file("tls.key")
    with pytest.raises(Denied, match="secret file"):
        resolve_read(repo, "deploy/id_rsa")
    with pytest.raises(Denied, match=".ssh"):
        resolve_write(repo, ".ssh/authorized_keys")


# --- always-deny writes ----------------------------------------------------


def test_git_write_denied(repo: Path) -> None:
    with pytest.raises(Denied, match=".git"):
        resolve_write(repo, ".git/config")
    with pytest.raises(Denied, match=".git"):
        resolve_write(repo, ".git/hooks/pre-commit")


def test_github_workflows_write_denied(repo: Path) -> None:
    with pytest.raises(Denied, match="workflow"):
        resolve_write(repo, ".github/workflows/ci.yml")
    # a non-workflow file under .github is allowed
    assert resolve_write(repo, ".github/ISSUE_TEMPLATE.md").name == "ISSUE_TEMPLATE.md"


def test_ci_lockfile_and_test_config_writes_denied() -> None:
    for name in (".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml"):
        assert deny_write_reason(PurePosixPath(name))
    for name in ("package-lock.json", "yarn.lock", "poetry.lock", "uv.lock", "go.sum"):
        assert deny_write_reason(PurePosixPath(name))
    for name in ("pytest.ini", "tox.ini", "setup.cfg", "jest.config.ts", "vitest.config.js"):
        assert deny_write_reason(PurePosixPath(name))
    assert deny_write_reason(PurePosixPath("src/__snapshots__/App.test.tsx.snap"))
    assert deny_write_reason(PurePosixPath("src/Button.test.tsx.snap"))


def test_ordinary_source_writes_allowed(repo: Path) -> None:
    assert deny_write_reason(PurePosixPath("src/app.py")) is None
    assert deny_write_reason(PurePosixPath("package.json")) is None  # scripts section is the gate's job
    assert resolve_write(repo, "src/new_module.py") == (repo / "src" / "new_module.py").resolve()


def test_circleci_write_denied() -> None:
    assert deny_write_reason(PurePosixPath(".circleci/config.yml"))
