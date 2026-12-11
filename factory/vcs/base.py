"""VCS adapter protocol (SPEC §13).

The factory always works on its *own* clone of ``--repo``; the source is never
modified. ``LocalVCS`` (M4) implements ``setup`` (``git clone --local``) and makes
``push``/``open_pr``/``wait_for_checks``/``comment_issue``/``merge_pr`` no-ops that
only log events. ``GitHubVCS`` (M10) talks to the REST API.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass
class ChecksResult:
    """Result of ``wait_for_checks`` (§13)."""

    status: str  # "success", "failure", "no_ci", "timeout"
    failed_logs: list[str] = field(default_factory=list)  # tail of each failed job's log


@runtime_checkable
class VCS(Protocol):
    def setup(self, source: str) -> Path: ...
    def commit(self, path: Path, message: str) -> str: ...
    def push(self, branch: str) -> None: ...
    def open_pr(self, branch: str, title: str, body: str) -> str: ...
    def wait_for_checks(self, pr_url: str, timeout_min: int) -> ChecksResult: ...
    def comment_issue(self, issue: int, body: str) -> None: ...
    def merge_pr(self, pr_url: str) -> None: ...
