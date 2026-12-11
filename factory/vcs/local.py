"""LocalVCS (SPEC §13): the factory's own clone of a local repo.

``setup`` makes ``git clone --local <--repo path> workspace/<run_id>/repo`` and
creates the run branch ``factory/<run_id>`` from the base branch. The agents only
ever work in that clone.

``push`` hands the work back (§13, §23.16): it fetches the run branch into the
source repo as a branch of the same name. Nothing else in the source repo changes:
not the checked-out branch, not the working files, no hooks run. If that branch is
checked out there, or has commits the run branch lacks, git refuses and the
refusal is logged; the run goes on. ``open_pr``, ``wait_for_checks``,
``comment_issue`` and ``merge_pr`` are no-ops that log an event, so the
orchestrator's ship phase can call the same interface as ``GitHubVCS`` (M10).

All git is run by factory code with the scrubbed env (§10.3); agents never call
git (CLAUDE.md rule 5).
"""

import shlex
from collections.abc import Mapping
from pathlib import Path

from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.sandbox.commands import execute
from factory.vcs.base import ChecksResult

GIT_TIMEOUT_S = 300


class LocalError(Exception):
    """A LocalVCS git operation failed."""


class LocalVCS:
    """Git over a local clone (§13)."""

    def __init__(
        self,
        run_id: str,
        repo_dir: Path,
        env: Mapping[str, str],
        *,
        events: EventWriter | None = None,
        source: str | None = None,
    ):
        self.run_id = run_id
        self.source = Path(source).expanduser().resolve() if source else None
        self.repo_dir = Path(repo_dir)
        self.env = dict(env)
        self.events = events
        self.run_branch = f"factory/{run_id}"

    def setup(self, source: str) -> Path:
        """Clone ``source`` locally and create the run branch. Idempotent: if the
        clone already exists (resume), it is reused."""
        src = Path(source).expanduser().resolve()
        self.source = src
        if not (src / ".git").exists():
            raise LocalError(f"{src}: not a git repository")
        if (self.repo_dir / ".git").exists():
            self._ensure_run_branch()
            return self.repo_dir
        self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        command = (
            f"git clone --local --quiet {shlex.quote(str(src))} {shlex.quote(str(self.repo_dir))}"
        )
        result = execute(command, self.repo_dir.parent, self.env, GIT_TIMEOUT_S)
        if not result.ok:
            raise LocalError(f"clone failed: {result.error or result.output}")
        self._ensure_run_branch()
        self._log("commit", {"action": "clone", "source": str(src), "branch": self.run_branch})
        return self.repo_dir

    def _ensure_run_branch(self) -> None:
        current = run_git(self.repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"], self.env)
        if current.stdout.strip() == self.run_branch:
            return
        exists = run_git(
            self.repo_dir, ["rev-parse", "--verify", "--quiet", self.run_branch], self.env
        )
        if exists.returncode == 0:
            run_git(self.repo_dir, ["checkout", "-q", self.run_branch], self.env)
        else:
            run_git(self.repo_dir, ["checkout", "-q", "-b", self.run_branch], self.env)

    def head(self) -> str:
        return run_git(self.repo_dir, ["rev-parse", "HEAD"], self.env).stdout.strip()

    def commit(self, path: Path, message: str) -> str:  # pragma: no cover - unused in M4
        run_git(path, ["add", "-A"], self.env)
        run_git(path, ["commit", "-m", message], self.env)
        return run_git(path, ["rev-parse", "HEAD"], self.env).stdout.strip()

    # --- hand-back to the source repo ------------------------------------------

    def push(self, branch: str) -> None:
        """Fetch ``branch`` from the clone into the source repo (same name). Never
        raises: a refusal is logged with git's message."""
        ok, message = self._fetch_into_source(branch)
        self._log("commit", {"action": "push", "branch": branch, "local": True,
                             "source": str(self.source) if self.source else None,
                             "ok": ok, "message": message})

    def _fetch_into_source(self, branch: str) -> tuple[bool, str]:
        if self.source is None:
            return False, "no source repo known"
        if not (self.source / ".git").exists():
            return False, f"{self.source}: not a git repository any more"
        ref = f"refs/heads/{branch}"
        proc = run_git(self.source, ["-c", "gc.auto=0", "fetch", "--quiet", "--no-tags",
                                     "--no-write-fetch-head", str(self.repo_dir), f"{ref}:{ref}"], self.env)
        if proc.returncode != 0:
            return False, " ".join((proc.stderr or proc.stdout).split())[-500:]
        return True, f"branch {branch} is in {self.source}"

    def location(self, branch: str) -> str:
        """Where a person finds the run's code, for the summary."""
        if self.source is None:
            return f"branch {branch} in {self.repo_dir}"
        return (f"branch {branch} in {self.source} "
                f"(review: git -C {shlex.quote(str(self.source))} diff HEAD...{branch})")

    # --- no-ops that only log (real work is GitHubVCS, M10) -----------------

    def open_pr(self, branch: str, title: str, body: str) -> str:
        self._log("commit", {"action": "open_pr", "branch": branch, "title": title, "local": True})
        return f"local://{self.run_id}/{branch}"

    def wait_for_checks(self, pr_url: str, timeout_min: int) -> ChecksResult:
        self._log("commit", {"action": "wait_for_checks", "pr": pr_url, "local": True})
        return ChecksResult(status="no_ci")

    def comment_issue(self, issue: int, body: str) -> None:
        self._log("commit", {"action": "comment_issue", "issue": issue, "local": True})

    def merge_pr(self, pr_url: str) -> None:
        self._log("merge", {"action": "merge_pr", "pr": pr_url, "local": True})

    def _log(self, type: str, detail: dict[str, object]) -> None:
        if self.events is not None:
            self.events.emit(type, station="ship", detail=detail)  # type: ignore[arg-type]
