"""Tiny git helpers for gate tests: build a repo, commit, mutate, read HEAD."""

import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

_IDENT = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *_IDENT, "-C", str(path), *args],
        capture_output=True, text=True, check=False,
    )


def write(path: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")


def init_repo(path: Path, files: Mapping[str, str]) -> str:
    """Init a repo with ``files`` in one commit. Returns the commit sha."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    write(path, files)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    return head(path)


def commit(path: Path, message: str = "change", *, delete: Iterable[str] = ()) -> str:
    for name in delete:
        (path / name).unlink(missing_ok=True)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return head(path)


def head(path: Path) -> str:
    return git(path, "rev-parse", "HEAD").stdout.strip()
