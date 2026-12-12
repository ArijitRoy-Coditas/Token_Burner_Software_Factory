"""§23.53: a half-written node_modules (install cut off) is cleared and the install retried."""

import os
import stat
from pathlib import Path

from factory.install import (
    broken_node_modules, install_dependencies, js_install_folder, reset_node_modules, run_install,
)

# Fake npm: fails like real npm while any installed manifest is empty, else "installs".
FAKE_NPM = """#!/usr/bin/env python3
import json, pathlib, sys
log = pathlib.Path(sys.argv[0]).with_name("calls.log")
log.write_text(log.read_text() + "x" if log.exists() else "x")
mods = pathlib.Path.cwd() / "node_modules"
for m in mods.glob("**/package.json") if mods.is_dir() else []:
    try:
        json.loads(m.read_text())
    except ValueError:
        print("npm error Invalid Version: "); sys.exit(1)
if (pathlib.Path.cwd() / "corrupt-after").exists() and mods.is_dir():
    print("npm error code ENOTEMPTY"); sys.exit(1)
(mods / "jest").mkdir(parents=True, exist_ok=True)
(mods / "jest" / "package.json").write_text(json.dumps({"name": "jest", "version": "29.7.0"}))
print("added 1 package")
"""


def _setup(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(npm.stat().st_mode | stat.S_IEXEC)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text('{"name": "app", "version": "1.0.0"}')
    return repo, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def _break(repo: Path) -> None:
    pkg = repo / "node_modules" / "@jest" / "expect"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text("")


def _calls(repo: Path) -> int:
    log = repo.parent / "bin" / "calls.log"
    return len(log.read_text()) if log.exists() else 0


def test_empty_manifest_is_found(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    assert broken_node_modules(repo) is None
    _break(repo)
    assert broken_node_modules(repo) == "@jest/expect"


def test_broken_tree_is_cleared_before_install(tmp_path: Path) -> None:
    repo, env = _setup(tmp_path)
    _break(repo)
    result = run_install("npm install --no-audit", repo, env, 30)
    assert result.ok, result.output
    assert not (repo / "node_modules" / "@jest").exists()
    assert _calls(repo) == 1


def test_failed_install_with_corruption_sign_is_retried_clean(tmp_path: Path) -> None:
    repo, env = _setup(tmp_path)
    (repo / "node_modules" / "left").mkdir(parents=True)
    (repo / "corrupt-after").write_text("")
    first = run_install("npm install", repo, env, 30)
    assert first.ok, first.output  # failed once with ENOTEMPTY, cleared, retried clean
    assert _calls(repo) == 2
    assert not (repo / "node_modules" / "left").exists()


def test_plain_failure_is_not_retried(tmp_path: Path) -> None:
    repo, env = _setup(tmp_path)
    bad = repo.parent / "bin" / "npm"
    bad.write_text("#!/bin/sh\necho x >> \"$(dirname \"$0\")/calls.log\"\n"
                   "echo 'npm error 404 Not Found - nope'\nexit 1\n")
    (repo / "node_modules").mkdir()
    result = run_install("npm install", repo, env, 30)
    assert not result.ok
    assert (repo / "node_modules").is_dir()


def test_install_dependencies_heals(tmp_path: Path) -> None:
    repo, env = _setup(tmp_path)
    (repo / ".git" / "info").mkdir(parents=True)
    _break(repo)
    assert install_dependencies(repo, ["npm install"], env, 30).ok


def test_prefix_folder_and_non_js(tmp_path: Path) -> None:
    assert js_install_folder("npm install --prefix server --no-audit", tmp_path) == tmp_path / "server"
    assert js_install_folder("pnpm --dir client install", tmp_path) == tmp_path / "client"
    assert js_install_folder(".venv/bin/python -m pip install -r r.txt", tmp_path) is None


def test_symlinked_modules_are_unlinked_not_deleted(tmp_path: Path) -> None:
    shared = tmp_path / "clone_modules"
    (shared / "keep").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "node_modules").symlink_to(shared, target_is_directory=True)
    assert reset_node_modules(wt)
    assert not (wt / "node_modules").exists()
    assert (shared / "keep").is_dir()
