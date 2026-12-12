"""A Node + React + Postgres project (SPEC §10.3, §10.5, §23.47).

- Each folder with its own package.json (server/, client/, apps/web) is installed
  in place, and its node_modules is linked into every worktree.
- The project's own variables (sandbox.pass_env / sandbox.env), e.g. DATABASE_URL,
  reach its tests and app, never a factory key; credentials in a URL are redacted.
- Doctor names unset example-env variables and checks Postgres is reachable.
"""

import json
from pathlib import Path

import pytest
import yaml

from factory import secrets
from factory.config import FactoryConfig, validate_config
from factory.gates.runner import detect_install, node_packages
from factory.install import exclude_linked_dirs, link_dependency_dirs
from factory.models import Commands
from factory.sandbox.commands import validate_commands
from factory.sandbox.env import apply_project_env, project_env, scrubbed_env
from factory.stations.preflight import check_project_env, env_example_names, postgres_endpoint, uses_postgres

from tests.gitfix import init_repo

PKG = json.dumps({"name": "x", "version": "1.0.0", "scripts": {"test": "jest"}})


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _config(tmp_path: Path, **sandbox: object) -> FactoryConfig:
    return FactoryConfig.model_validate({
        "team": "t", "home": str(tmp_path / "home"),
        "providers": {"nv": {"base_url": "https://x/v1", "api_key_env": "FACTORY_NV_KEY"}},
        "models": {"m": {"provider": "nv", "id": "x/m", "context": 8000}},
        "default": {"model": "m"}, "sandbox": sandbox,
    })


@pytest.fixture(autouse=True)
def _reset_project_env(tmp_path: Path):
    yield
    apply_project_env(_config(tmp_path))  # back to no project variables for other tests


# --- install and link -------------------------------------------------------------------


def test_server_and_client_folders_are_installed_in_place(tmp_path: Path) -> None:
    repo = _write(tmp_path / "r", {
        "package.json": PKG, "package-lock.json": "{}",
        "server/package.json": PKG, "server/package-lock.json": "{}",
        "client/package.json": PKG, "client/yarn.lock": "",
        "apps/web/package.json": PKG,
        "node_modules/dep/package.json": PKG, "docs/readme.md": "x",
    })
    assert node_packages(repo) == ["apps/web", "client", "server"]
    install = detect_install(repo)
    assert install == [
        "npm ci --no-audit --no-fund",
        "npm install --prefix apps/web --no-package-lock --no-audit --no-fund",
        "yarn --cwd client install --frozen-lockfile",
        "npm ci --prefix server --no-audit --no-fund",
    ]
    assert validate_commands(Commands(runner="generic", install=install)) == []


def test_workspaces_root_install_covers_the_packages(tmp_path: Path) -> None:
    repo = _write(tmp_path / "r", {
        "package.json": json.dumps({"name": "x", "workspaces": ["server", "client"]}),
        "package-lock.json": "{}", "server/package.json": PKG, "client/package.json": PKG,
    })
    assert node_packages(repo) == [] and detect_install(repo) == ["npm ci --no-audit --no-fund"]


def test_odd_folder_names_are_never_put_in_a_command(tmp_path: Path) -> None:
    repo = _write(tmp_path / "r", {"we ird;rm/package.json": PKG, "ok/package.json": PKG})
    assert node_packages(repo) == ["ok"]


def test_nested_node_modules_are_linked_and_ignored(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    init_repo(clone, {"package.json": PKG, "server/package.json": PKG, "client/package.json": PKG,
                      "client/src/App.jsx": "export default 1;\n"})
    for folder in ("node_modules", "server/node_modules/express", "client/node_modules/react"):
        (clone / folder).mkdir(parents=True)
    worktree = tmp_path / "wt"
    for folder in ("server", "client"):
        (worktree / folder).mkdir(parents=True)
    linked = link_dependency_dirs(clone, worktree)
    assert linked == ["node_modules", "client/node_modules", "server/node_modules"]
    assert (worktree / "server" / "node_modules" / "express").is_dir()
    assert (worktree / "client" / "node_modules").is_symlink()
    exclude_linked_dirs(clone)
    assert "node_modules" in (clone / ".git" / "info" / "exclude").read_text().splitlines()
    assert link_dependency_dirs(clone, worktree) == []  # idempotent


# --- the project's environment --------------------------------------------------------


def test_project_env_reaches_scrubbed_env_and_url_credentials_are_redacted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "postgres://app:s3cretpw@localhost:5432/shop_test"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("PGPASSWORD", "another-secret")
    monkeypatch.setenv("GH_TOKEN", "ghp_" + "q" * 36)
    secrets.clear_file_values()
    config = _config(tmp_path, pass_env=["DATABASE_URL", "PGPASSWORD", "NOT_SET_ANYWHERE"],
                     env={"NODE_ENV": "test", "PORT": "4000"})
    apply_project_env(config)
    env = scrubbed_env(tmp_path / "sbx")
    assert env["DATABASE_URL"] == url and env["NODE_ENV"] == "test" and env["PORT"] == "4000"
    assert "NOT_SET_ANYWHERE" not in env and "GH_TOKEN" not in env
    assert env["HOME"] == str(tmp_path / "sbx")  # the factory's own values win
    redacted = secrets.redact(f"connect {url} as app:s3cretpw@db; password another-secret on localhost")
    assert "s3cretpw" not in redacted and "another-secret" not in redacted and "localhost" in redacted


def test_secrets_file_value_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    file = tmp_path / "secrets.env"
    file.write_text("DATABASE_URL=postgres://u:pw123456@db:5432/t\n", encoding="utf-8")
    secrets.load_file(file)
    try:
        apply_project_env(_config(tmp_path, pass_env=["DATABASE_URL"]))
        assert project_env()["DATABASE_URL"].endswith("@db:5432/t")
    finally:
        secrets.clear_file_values()


@pytest.mark.parametrize("sandbox,fragment", [
    ({"pass_env": ["FACTORY_NV_KEY"]}, "factory key"),
    ({"pass_env": ["PATH"]}, "the factory sets PATH"),
    ({"env": {"HOME": "/x"}}, "the factory sets HOME"),
    ({"pass_env": ["GH_TOKEN"]}, "the factory sets GH_TOKEN"),
    ({"env": {"JWT_SECRET": "x"}}, "looks secret"),
    ({"pass_env": ["bad-name"]}, "pass_env"),
])
def test_config_keeps_factory_keys_and_fixed_vars_out(tmp_path: Path, sandbox: dict, fragment: str) -> None:
    raw = yaml.safe_load(yaml.safe_dump({
        "team": "t", "providers": {"nv": {"base_url": "https://x/v1", "api_key_env": "FACTORY_NV_KEY"}},
        "models": {"m": {"provider": "nv", "id": "x/m", "context": 8000}}, "default": {"model": "m"},
        "sandbox": sandbox}))
    config, errors = validate_config(raw, check_env=False)
    assert config is None and any(fragment in e for e in errors), errors


# --- doctor -----------------------------------------------------------------------------------


def test_uses_postgres_evidence(tmp_path: Path) -> None:
    assert uses_postgres(_write(tmp_path / "a", {"server/package.json": json.dumps(
        {"dependencies": {"express": "4", "pg": "8"}})})) == "pg in server/package.json"
    assert uses_postgres(_write(tmp_path / "b", {"package.json": json.dumps(
        {"dependencies": {"knex": "3"}})})) == "knex in ./package.json"
    assert uses_postgres(_write(tmp_path / "c", {"requirements.txt": "psycopg2-binary==2.9\n"}))
    assert uses_postgres(_write(tmp_path / "d", {"docker-compose.yml": "services:\n  db:\n    image: postgres:16\n"}))
    assert uses_postgres(_write(tmp_path / "e", {"package.json": PKG})) is None


def test_env_example_names_only(tmp_path: Path) -> None:
    repo = _write(tmp_path / "r", {".env.example": "# db\nDATABASE_URL=postgres://u:p@h/db\nexport JWT_SECRET=change-me\n",
                                   "server/package.json": PKG, "server/.env.sample": "PORT=4000\nDATABASE_URL=\n"})
    assert env_example_names(repo) == ["DATABASE_URL", "JWT_SECRET", "PORT"]


def test_postgres_endpoint_forms() -> None:
    assert postgres_endpoint({"DATABASE_URL": "postgresql://u:p@db.local:6543/x"}) == ("db.local", 6543)
    assert postgres_endpoint({"DATABASE_URL": "postgres:///x"}) == ("localhost", 5432)
    assert postgres_endpoint({"PGHOST": "h", "PGPORT": "5433"}) == ("h", 5433)
    assert postgres_endpoint({"PGDATABASE": "x"}) == ("localhost", 5432)
    assert postgres_endpoint({}) is None


def test_check_project_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _write(tmp_path / "r", {"server/package.json": json.dumps({"dependencies": {"pg": "8"}}),
                                   ".env.example": "DATABASE_URL=\nJWT_SECRET=\n"})
    config = _config(tmp_path)
    apply_project_env(config)
    checks = {c.name: c for c in check_project_env(config, repo)}
    assert checks["project env"].status == "warn" and "DATABASE_URL, JWT_SECRET" in checks["project env"].detail
    assert checks["postgres"].status == "warn" and "sandbox.pass_env" in checks["postgres"].detail

    monkeypatch.setenv("DATABASE_URL", "postgres://u:pw@127.0.0.1:5999/t")
    monkeypatch.setenv("JWT_SECRET", "x" * 20)
    config = _config(tmp_path, pass_env=["DATABASE_URL", "JWT_SECRET"])
    apply_project_env(config)

    def refused(address, timeout):  # noqa: ANN001, ANN202
        raise ConnectionRefusedError(111, "refused")

    checks = {c.name: c for c in check_project_env(config, repo, connect=refused)}
    assert checks["project env"].status == "ok"
    assert checks["postgres"].status == "fail" and "127.0.0.1:5999" in checks["postgres"].detail
    assert "pw" not in checks["postgres"].detail
    seen = []
    checks = {c.name: c for c in check_project_env(config, repo, connect=lambda a, timeout: seen.append(a))}
    assert checks["postgres"].status == "ok" and seen == [("127.0.0.1", 5999)]
