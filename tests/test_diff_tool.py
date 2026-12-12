"""§23.55: the review diff leaves out test reports and honours ``path``."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.stations.reviewer import small_review_diff
from factory.tools.diff import diff

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=ENV, check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    _git(tmp_path, "init", "-q")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "leave.ts").write_text("export const a = 1;\n")
    (tmp_path / "junit.xml").write_text("<testsuites tests='1'/>\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").strip()
    (tmp_path / "src" / "leave.ts").write_text("export const a = 2;\nexport const cancel = true;\n")
    (tmp_path / "src" / "dashboard.ts").write_text("export const d = 1;\n")
    (tmp_path / "junit.xml").write_text("<testsuites tests='2'>" + "<testcase/>" * 500 + "</testsuites>\n")
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "junit.xml").write_text("<x/>\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "task")
    return tmp_path, base


def _ctx(repo: Path, base: str) -> SimpleNamespace:
    return SimpleNamespace(workdir=repo, diff_base=base, env=ENV)


def test_whole_diff_leaves_out_test_reports(repo: tuple[Path, str]) -> None:
    out = diff(_ctx(*repo), {})
    assert "src/leave.ts" in out and "src/dashboard.ts" in out
    assert "junit.xml" not in out


def test_path_gives_one_file(repo: tuple[Path, str]) -> None:
    out = diff(_ctx(*repo), {"path": "src/leave.ts"})
    assert "src/leave.ts" in out and "dashboard" not in out
    assert diff(_ctx(*repo), {"path": "./src/dashboard.ts"}).count("diff --git") == 1
    assert "testcase" in diff(_ctx(*repo), {"path": "junit.xml"})  # asked for by name: shown


@pytest.mark.parametrize("bad", ["../etc/passwd", "/etc/passwd", "--output=x", ":(top)", "a/../../b"])
def test_unsafe_paths_are_refused(repo: tuple[Path, str], bad: str) -> None:
    assert diff(_ctx(*repo), {"path": bad}).startswith("error:")


def test_inline_review_patch_leaves_out_test_reports(repo: tuple[Path, str]) -> None:
    path, base = repo
    patch = small_review_diff(path, base, ENV)
    assert patch is not None and "src/leave.ts" in patch and "junit.xml" not in patch
