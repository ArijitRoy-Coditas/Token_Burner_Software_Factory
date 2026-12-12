"""GitHubVCS (SPEC §13, FR-17, §23.46): fork, clone, push and pull request.

Everything here is factory code; agents never run git or talk to GitHub (AC-17.6).

Auth: one GitHub token from ``secrets.github_token``: ``github.run_token_env`` /
``setup_token_env`` when set, else ``GH_TOKEN`` / ``GITHUB_TOKEN``, else the
GitHub CLI's own login (``gh auth token``), so ``gh auth login`` is enough. The
token goes only to the GitHub API (an ``Authorization`` header) and to ``git``
over HTTPS as an ``http.<url>.extraheader`` passed in ``GIT_CONFIG_*`` variables
of that one git process. It is never on a command line, in a remote URL or in
``.git/config``, and never in the env of agent commands, builds or tests
(§10.3: those get the scrubbed env).

Flow:

- ``setup_source`` (``factory setup-repo``, or ``factory run --repo <github url>``)
  forks the repo (unless you own it, or ``github.fork`` is false), waits for the
  fork, clones it into ``<home>/sources/<owner>__<repo>`` (or fetches when the
  clone exists), points the base branch at the newest upstream commit, and writes
  ``.git/factory-github.json`` (``GitHubSource``).
- A run whose ``--repo`` carries that marker (also a run started from the
  dashboard) uses ``GitHubVCS``: LocalVCS (own clone, run branch, hand-back into
  the source clone) plus ``git push`` of the run branch to ``push_repo`` after
  every merged task and at the end, and a pull request at the end
  (``github.pr_target``). A push or PR failure is logged and never fails a run:
  the code is still in the source clone.
"""

import base64
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from factory import secrets
from factory.config import GitHubConfig
from factory.events import EventWriter
from factory.gates.integrity import run_git
from factory.models import GitHubSource
from factory.runstore import atomic_write_text
from factory.vcs.local import LocalVCS

API_URL = "https://api.github.com"
WEB_URL = "https://github.com"
MARKER = "factory-github.json"  # inside the source clone's .git/
FORK_REMOTE = "fork"
FORK_WAIT_S = 300
FORK_POLL_S = 5
_NAME = r"[A-Za-z0-9_.-]+"
_OWNER_REPO = re.compile(rf"^({_NAME})/({_NAME})$")
_SSH = re.compile(rf"^(?:ssh://)?git@github\.com[:/]({_NAME})/({_NAME})$")


class GitHubError(Exception):
    """A GitHub API or git-over-HTTPS step failed (message redacted)."""


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @classmethod
    def parse(cls, full_name: str) -> "RepoRef":
        return parse_repo(full_name)


# --- parsing ------------------------------------------------------------------


def _clean(owner: str, name: str) -> RepoRef:
    name = name[:-4] if name.endswith(".git") else name
    if not owner or not name or {owner, name} & {".", ".."}:
        raise GitHubError(f"not a GitHub repository: {owner}/{name}")
    return RepoRef(owner, name)


def _url_parts(text: str) -> list[str] | None:
    """Path parts of a github.com URL (scheme optional), else None."""
    url = urlparse(text if "://" in text else "https://" + text)
    if url.hostname not in ("github.com", "www.github.com"):
        return None
    return [p for p in url.path.split("/") if p]


def parse_repo(text: str) -> RepoRef:
    """``owner/repo``, ``https://github.com/owner/repo(.git)`` (also with
    ``/issues/80``, ``/tree/main`` …), ``github.com/owner/repo`` or
    ``git@github.com:owner/repo.git``."""
    text = text.strip().rstrip("/")
    for pattern in (_SSH, _OWNER_REPO):
        match = pattern.match(text)
        if match:
            return _clean(match.group(1), match.group(2))
    parts = _url_parts(text) if "github.com" in text else None
    if parts and len(parts) >= 2 and all(re.fullmatch(_NAME, p) for p in parts[:2]):
        return _clean(parts[0], parts[1])
    raise GitHubError(f"not a GitHub repository: {text!r} (use owner/repo or https://github.com/owner/repo)")


def parse_issue(text: str) -> tuple[RepoRef | None, int]:
    """``80``, ``#80`` or ``https://github.com/owner/repo/issues/80``."""
    text = text.strip()
    if re.fullmatch(r"#?\d+", text):
        return None, int(text.lstrip("#"))
    parts = _url_parts(text) or []
    if len(parts) >= 4 and parts[2] in ("issues", "pull") and parts[3].isdigit():
        return _clean(parts[0], parts[1]), int(parts[3])
    raise GitHubError(f"not a GitHub issue: {text!r} (use 80 or https://github.com/owner/repo/issues/80)")


def is_github_source(text: str, cwd: Path | None = None) -> bool:
    """True for a GitHub URL, or ``owner/repo`` that is not a local path."""
    base = cwd or Path.cwd()
    if (base / Path(text).expanduser()).exists():
        return False
    try:
        parse_repo(text)
    except GitHubError:
        return False
    return True


# --- auth -----------------------------------------------------------------------


def token_names(config: GitHubConfig) -> list[str | None]:
    return [config.run_token_env, config.setup_token_env]


def find_token(config: GitHubConfig) -> tuple[str, str]:
    """``(token, source)``; GitHubError with what to do when there is none."""
    found = secrets.github_token(token_names(config))
    if found is None:
        names = " or ".join(n for n in [*filter(None, token_names(config)), "GH_TOKEN"])
        raise GitHubError(f"no GitHub token: run `gh auth login`, or set {names} in "
                          "~/.config/factory/secrets.env")
    return found


def git_auth_env(token: str, web_url: str = WEB_URL) -> dict[str, str]:
    """Env for ONE git process: the token as an HTTP header for ``web_url`` only,
    given through ``GIT_CONFIG_*`` (git ≥ 2.31), so it is never in argv or on disk.
    Prompts are off so a bad token fails instead of waiting for a password."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{web_url.rstrip('/')}/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
    }


# A shared office network drops DNS and connections now and then (live run, 12 Dec):
# network git steps retry these before they count as failed (§23.49).
_TRANSIENT = re.compile(r"Could not resolve host|Connection (?:reset|refused|timed out)|Failed to connect|"
                        r"Operation timed out|TLS|SSL|HTTP 5\d\d|The requested URL returned error: 5\d\d|"
                        r"early EOF|RPC failed|Temporary failure", re.IGNORECASE)
NETWORK_RETRY_WAITS_S = (3, 10, 30)
_REFUSED = re.compile(r"Permission to .* denied|403|Authentication failed|could not read Username|"
                      r"Invalid username or password|denied to", re.IGNORECASE)


def _git(workdir: Path, args: list[str], env: Mapping[str, str], token: str | None = None,
         web_url: str = WEB_URL, sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str]:
    full_env = {**env, **(git_auth_env(token, web_url) if token else {})}
    network = bool(args) and args[0] in ("clone", "fetch", "push", "ls-remote")
    for wait in (*NETWORK_RETRY_WAITS_S, None):
        proc = run_git(workdir, args, full_env)
        message = " ".join((proc.stderr or proc.stdout or "").split())[-500:]
        if proc.returncode == 0 or not network or wait is None or not _TRANSIENT.search(message):
            return proc.returncode == 0, secrets.redact(message)
        sleep(wait)
    return False, secrets.redact(message)


# --- REST API -------------------------------------------------------------------


class GitHubAPI:
    """The few REST calls the factory needs (§13). Errors are redacted GitHubError."""

    def __init__(self, token: str, *, base_url: str = API_URL, transport: httpx.BaseTransport | None = None,
                 timeout: float = 30.0, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._client = httpx.Client(base_url=base_url, transport=transport, timeout=timeout, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "software-factory"})
        self.sleep, self.clock = sleep, clock

    def __enter__(self) -> "GitHubAPI":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _call(self, method: str, path: str, *, ok: Iterable[int] = (), **kwargs: Any) -> httpx.Response:
        for wait in (*NETWORK_RETRY_WAITS_S, None):  # DNS/connection drops on a shared network
            try:
                response = self._client.request(method, path, **kwargs)
                break
            except httpx.TransportError as exc:
                if wait is None:
                    raise GitHubError(secrets.redact(f"{method} {path}: {type(exc).__name__}: {exc}")) from None
                self.sleep(wait)
            except httpx.HTTPError as exc:
                raise GitHubError(secrets.redact(f"{method} {path}: {type(exc).__name__}: {exc}")) from None
        if response.status_code >= 400 and response.status_code not in ok:
            raise GitHubError(secrets.redact(f"{method} {path}: HTTP {response.status_code}: "
                                             f"{_message(response)}"))
        return response

    def login(self) -> str:
        return str(self._call("GET", "/user").json()["login"])

    def repo(self, ref: RepoRef) -> dict[str, Any]:
        return self._call("GET", f"/repos/{ref.full_name}").json()

    def issue(self, ref: RepoRef, number: int) -> dict[str, Any]:
        return self._call("GET", f"/repos/{ref.full_name}/issues/{number}").json()

    def fork(self, ref: RepoRef) -> RepoRef:
        """Create (or find, if it exists) your fork; returns its name (it may differ)."""
        data = self._call("POST", f"/repos/{ref.full_name}/forks", json={"default_branch_only": False}).json()
        return parse_repo(data["full_name"])

    def wait_for_branch(self, ref: RepoRef, branch: str, timeout_s: float = FORK_WAIT_S) -> None:
        """A new fork is created in the background: wait until its branch exists."""
        deadline = self.clock() + timeout_s
        while True:
            response = self._call("GET", f"/repos/{ref.full_name}/branches/{branch}", ok=(404, 409))
            if response.status_code == 200:
                return
            if self.clock() >= deadline:
                raise GitHubError(f"{ref.full_name}: branch {branch} not ready after {int(timeout_s)} s")
            self.sleep(FORK_POLL_S)

    def sync_fork(self, ref: RepoRef, branch: str) -> bool:
        """Bring the fork's ``branch`` up to its upstream (GitHub's merge-upstream), so a
        PR inside the fork shows only the run's commits. False when GitHub cannot (it
        diverged): the run still starts from the newest upstream commit."""
        response = self._call("POST", f"/repos/{ref.full_name}/merge-upstream", ok=(409, 422),
                              json={"branch": branch})
        return response.status_code < 400

    def create_pr(self, ref: RepoRef, *, head: str, base: str, title: str, body: str) -> str:
        """Open a PR (or return the open one for ``head``); returns its URL."""
        response = self._call("POST", f"/repos/{ref.full_name}/pulls", ok=(422,),
                              json={"title": title, "head": head, "base": base, "body": body,
                                    "maintainer_can_modify": True})
        if response.status_code != 422:
            return str(response.json()["html_url"])
        existing = self._call("GET", f"/repos/{ref.full_name}/pulls",
                              params={"head": head if ":" in head else f"{ref.owner}:{head}", "state": "open"}).json()
        if existing:
            return str(existing[0]["html_url"])
        raise GitHubError(secrets.redact(f"POST /repos/{ref.full_name}/pulls: HTTP 422: {_message(response)}"))

    def create_repo(self, name: str, *, private: bool, description: str = "") -> RepoRef:
        """Create ``name`` under your account with a first commit (or return it when it
        exists), so it can be cloned at once."""
        response = self._call("POST", "/user/repos", ok=(422,), json={
            "name": name, "private": private, "auto_init": True, "description": description})
        if response.status_code == 422:
            return parse_repo(f"{self.login()}/{name}")
        return parse_repo(response.json()["full_name"])

    def open_issues(self, ref: RepoRef) -> list[dict[str, Any]]:
        """Open issues (not pull requests), oldest first."""
        items = self._call("GET", f"/repos/{ref.full_name}/issues",
                           params={"state": "open", "sort": "created", "direction": "asc", "per_page": 100}).json()
        return [i for i in items if isinstance(i, dict) and "pull_request" not in i]

    def close_issue(self, ref: RepoRef, number: int) -> None:
        self._call("PATCH", f"/repos/{ref.full_name}/issues/{number}", json={"state": "closed"})

    def comment(self, ref: RepoRef, number: int, body: str) -> None:
        self._call("POST", f"/repos/{ref.full_name}/issues/{number}/comments", json={"body": body})


def _message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(data, dict):
        errors = data.get("errors")
        detail = f" ({json.dumps(errors)[:300]})" if errors else ""
        return f"{data.get('message', '')}{detail}"[:500]
    return str(data)[:300]


# --- setup: fork + clone into <home>/sources ----------------------------------------


def source_dir(home: Path, ref: RepoRef) -> Path:
    return Path(home) / "sources" / f"{ref.owner}__{ref.name}"


def read_marker(repo: Path) -> GitHubSource | None:
    path = Path(repo) / ".git" / MARKER
    if not path.is_file():
        return None
    try:
        return GitHubSource.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def setup_source(
    ref: RepoRef,
    config: GitHubConfig,
    home: Path,
    env: Mapping[str, str],
    *,
    api: GitHubAPI,
    token: str,
    web_url: str = WEB_URL,
    log: Callable[[str], None] = lambda _m: None,
) -> tuple[Path, GitHubSource]:
    """Fork (when needed) and clone/refresh ``ref`` into ``<home>/sources``.
    Returns the local path to pass as ``--repo`` and the facts recorded in it."""
    login = api.login()
    upstream = api.repo(ref)
    ref = parse_repo(str(upstream.get("full_name") or ref.full_name))  # canonical case
    base = config.pr_base or str(upstream.get("default_branch") or "main")
    own = login.lower() == ref.owner.lower()
    if config.fork and not own:
        log(f"forking {ref.full_name} into {login} …")
        push = api.fork(ref)
        api.wait_for_branch(push, base)
        if not api.sync_fork(push, base):
            log(f"note: {push.full_name} {base} has its own commits; GitHub could not bring it up to "
                f"{ref.full_name}, so a PR in the fork may show extra commits (pr_target: upstream avoids that)")
    else:
        if not own and not (upstream.get("permissions") or {}).get("push"):
            raise GitHubError(f"{login} cannot push to {ref.full_name}: set github.fork: true to work on a fork")
        push = ref
    path = source_dir(home, ref)
    _clone_or_fetch(path, push, env, token, web_url, log)
    forked = push != ref
    if forked:
        _set_remote(path, "upstream", f"{web_url}/{ref.full_name}.git", env)
        ok, message = _git(path, ["fetch", "--quiet", "--no-tags", "upstream", base], env, token, web_url)
        if not ok:
            raise GitHubError(f"fetch {ref.full_name} {base} failed: {message}")
    start = f"{'upstream' if forked else 'origin'}/{base}"
    ok, message = _git(path, ["checkout", "--quiet", "--force", "-B", base, start], env)
    if not ok:
        raise GitHubError(f"cannot check out {start} in {path}: {message}")
    source = GitHubSource(upstream=ref.full_name, push_repo=push.full_name, forked=forked,
                          base_branch=base, login=login)
    atomic_write_text(path / ".git" / MARKER, source.model_dump_json(indent=2) + "\n")
    return path, source


def _clone_or_fetch(path: Path, push: RepoRef, env: Mapping[str, str], token: str, web_url: str,
                    log: Callable[[str], None]) -> None:
    url = f"{web_url}/{push.full_name}.git"
    if (path / ".git").is_dir():
        _set_remote(path, "origin", url, env)
        ok, message = _git(path, ["fetch", "--quiet", "--prune", "--no-tags", "origin"], env, token, web_url)
        if not ok:
            raise GitHubError(f"fetch {push.full_name} failed: {message}")
        return
    if path.exists() and any(path.iterdir()):
        raise GitHubError(f"{path} exists and is not a git clone; move it away first")
    path.parent.mkdir(parents=True, exist_ok=True)
    log(f"cloning {push.full_name} into {path} …")
    ok, message = _git(path.parent, ["clone", "--quiet", "--no-tags", url, str(path)], env, token, web_url)
    if not ok:
        raise GitHubError(f"clone {push.full_name} failed: {message}")


def _set_remote(path: Path, name: str, url: str, env: Mapping[str, str]) -> None:
    exists = run_git(path, ["remote", "get-url", name], env).returncode == 0
    run_git(path, ["remote", "set-url" if exists else "add", name, url], env)


def ticket_from_issue(api: GitHubAPI, ref: RepoRef, number: int) -> str:
    """The issue as a ticket: its title as the heading, its body, and where it came from."""
    issue = api.issue(ref, number)
    title = str(issue.get("title") or f"Issue {number}").strip()
    body = str(issue.get("body") or "").strip()
    return f"# {title}\n\n{body}\n\nGitHub issue: {WEB_URL}/{ref.full_name}/issues/{number}\n"


# --- the run's VCS ----------------------------------------------------------------


class GitHubVCS(LocalVCS):
    """LocalVCS plus a push of the run branch to GitHub and a pull request."""

    def __init__(
        self,
        run_id: str,
        repo_dir: Path,
        env: Mapping[str, str],
        *,
        github: GitHubSource,
        config: GitHubConfig,
        events: EventWriter | None = None,
        source: str | None = None,
        api_factory: Callable[[str], GitHubAPI] | None = None,
        web_url: str = WEB_URL,
    ):
        super().__init__(run_id, repo_dir, env, events=events, source=source)
        self.github = github
        self.config = config
        self.api_factory = api_factory
        self.web_url = web_url.rstrip("/")
        self.pushed: str | None = None  # the last branch pushed to GitHub
        self.ssh = False  # switched to SSH after GitHub refused the token for a push (§23.49)
        # Builds the trail folder (factory-logs/, FACTORY.md) to publish with push_branch.
        self.trail: Callable[[], Path | None] | None = None

    def setup(self, source: str) -> Path:
        """LocalVCS setup, plus the remote ``fork``: the source clone's own ``origin``
        (set by ``setup_source`` to ``push_repo``)."""
        path = super().setup(source)
        _set_remote(path, FORK_REMOTE, self._fork_url(), self.env)
        return path

    def _fork_url(self) -> str:
        if self.source is not None:
            origin = run_git(self.source, ["remote", "get-url", "origin"], self.env)
            if origin.returncode == 0 and origin.stdout.strip():
                return origin.stdout.strip()
        return f"{self.web_url}/{self.github.push_repo}.git"

    def _remote(self, args: list[str], token: str | None) -> tuple[bool, str]:
        """A git step against GitHub: HTTPS with the token, or SSH (your SSH key) once
        GitHub refused the token, e.g. a token without write access (§23.49)."""
        if not self.ssh:
            ok, message = _git(self.repo_dir, args, self.env, token, self.web_url)
            if ok or not _REFUSED.search(message) or self.web_url != WEB_URL:
                return ok, message
            self.ssh = True
            _set_remote(self.repo_dir, FORK_REMOTE, f"git@github.com:{self.github.push_repo}.git", self.env)
            self._log("commit", {"action": "switch_to_ssh", "ok": True,
                                 "message": f"GitHub refused the token ({message[:160]}); using SSH"})
        env = {**self.env, "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"}
        if os.environ.get("SSH_AUTH_SOCK"):
            env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]  # a socket path, not a secret
        return _git(self.repo_dir, args, env)

    def _api(self, token: str) -> GitHubAPI:
        return (self.api_factory or GitHubAPI)(token)

    def push(self, branch: str) -> None:
        """Hand back into the source clone, then push the branch to GitHub, and (with
        ``push_branch``) the work plus the trail to that branch. Never raises."""
        super().push(branch)
        ok, message = self._push_github(branch)
        if ok:
            self.pushed = branch
        self._log("commit", {"action": "push", "branch": branch, "remote": self.github.push_repo,
                             "ok": ok, "message": message})
        target = self.config.push_branch
        if ok and target:
            ok2, message2 = self._publish(branch, target)
            self._log("commit", {"action": "push", "branch": target, "remote": self.github.push_repo,
                                 "ok": ok2, "message": message2})

    def backup(self, branch: str) -> None:
        """Push a task branch (work in progress) to GitHub under its own name, never to
        push_branch. Forced: it is only a backup of the factory's own branch."""
        try:
            token, _source = find_token(self.config)
        except GitHubError as exc:
            self._log("commit", {"action": "backup", "branch": branch, "ok": False, "message": str(exc)})
            return
        ref = f"refs/heads/{branch}"
        ok, message = self._remote(["push", "--quiet", "--no-verify", "--force", FORK_REMOTE, f"{ref}:{ref}"], token)
        self._log("commit", {"action": "backup", "branch": branch, "remote": self.github.push_repo, "ok": ok,
                             "message": message if not ok else f"backed up to {self.branch_url(branch)}"})

    def _publish(self, branch: str, target: str) -> tuple[bool, str]:
        """Fast-forward ``target`` on GitHub to the run branch plus one trail commit on top."""
        try:
            token, _source = find_token(self.config)
        except GitHubError as exc:
            return False, str(exc)
        head = run_git(self.repo_dir, ["rev-parse", f"refs/heads/{branch}"], self.env).stdout.strip()
        remote = self._remote_head(target, token)
        try:
            sha = self._trail_commit(head, remote) if self.trail is not None else head
        except (GitHubError, OSError) as exc:
            sha, note = head, f" (trail not added: {exc})"
        else:
            note = ""
        ok, message = self._remote(["push", "--quiet", "--no-verify", FORK_REMOTE, f"{sha}:refs/heads/{target}"], token)
        return ok, (f"{target} is now {sha[:10]} on {self.github.push_repo}{note}" if ok else message)

    def _remote_head(self, target: str, token: str) -> str | None:
        """The remote ``target`` commit, fetched so it can be a parent; None if it has none."""
        ok, _m = self._remote(["fetch", "--quiet", "--no-tags", FORK_REMOTE,
                               f"+refs/heads/{target}:refs/factory/remote-{target}"], token)
        if not ok:
            return None
        proc = run_git(self.repo_dir, ["rev-parse", "--verify", "-q", f"refs/factory/remote-{target}"], self.env)
        return proc.stdout.strip() or None

    def _trail_commit(self, head: str, remote: str | None) -> str:
        """A commit whose tree is ``head``'s plus the trail files, parented on ``head`` (and
        on the remote branch when that is not already in ``head``'s history, so the push
        is a fast-forward). Built with a private index: the run branch never changes."""
        folder = self.trail() if self.trail else None
        if folder is None or not Path(folder).is_dir():
            return head
        index = self.repo_dir / ".git" / "factory-trail-index"
        env = {**self.env, "GIT_INDEX_FILE": str(index)}
        index.unlink(missing_ok=True)
        names = sorted(p.name for p in Path(folder).iterdir())  # factory-logs, FACTORY.md: never `add -A`,
        steps = [["read-tree", head], ["--work-tree", str(folder), "add", "-f", "--", *names]]  # which deletes
        for args in steps:
            proc = run_git(self.repo_dir, args, env)
            if proc.returncode != 0:
                raise GitHubError(f"git {args[0]} failed: {(proc.stderr or proc.stdout)[-300:]}")
        tree = run_git(self.repo_dir, ["write-tree"], env).stdout.strip()
        index.unlink(missing_ok=True)
        if remote and run_git(self.repo_dir, ["rev-parse", f"{remote}^{{tree}}"], self.env).stdout.strip() == tree \
                and run_git(self.repo_dir, ["merge-base", "--is-ancestor", head, remote], self.env).returncode == 0:
            return remote  # nothing new since the last publish: no empty trail commit
        parents = ["-p", head]
        if remote and remote != head and run_git(
                self.repo_dir, ["merge-base", "--is-ancestor", remote, head], self.env).returncode != 0:
            parents += ["-p", remote]
        from factory.gates.task_gate import GIT_USER

        proc = run_git(self.repo_dir, [*GIT_USER, "commit-tree", tree, *parents, "-m",
                                       "factory: trail (FACTORY.md, factory-logs/) for " + self.run_id], self.env)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise GitHubError(f"git commit-tree failed: {(proc.stderr or '')[-300:]}")
        return proc.stdout.strip()

    def _push_github(self, branch: str) -> tuple[bool, str]:
        try:
            token, _source = find_token(self.config)
        except GitHubError as exc:
            return False, str(exc)
        ref = f"refs/heads/{branch}"
        ok, message = self._remote(["push", "--quiet", "--no-verify", FORK_REMOTE, f"{ref}:{ref}"], token)
        if ok:
            return True, f"pushed to {self.branch_url(branch)}"
        return False, message or "git push failed"

    def open_pr(self, branch: str, title: str, body: str) -> str:
        """Open the PR ``github.pr_target`` names; "" when none was opened."""
        target = self.config.pr_target
        if target == "none" or self.pushed != branch:
            reason = "pr_target is none" if target == "none" else "the branch is not on GitHub (push failed)"
            self._log("commit", {"action": "open_pr", "branch": branch, "ok": False, "message": reason})
            return ""
        repo = RepoRef.parse(self.github.upstream if target == "upstream" else self.github.push_repo)
        push = RepoRef.parse(self.github.push_repo)
        head = branch if repo == push else f"{push.owner}:{branch}"
        try:
            token, _source = find_token(self.config)
            with self._api(token) as api:
                url = api.create_pr(repo, head=head, base=self.github.base_branch, title=title, body=body)
        except GitHubError as exc:
            self._log("commit", {"action": "open_pr", "branch": branch, "ok": False, "message": str(exc)})
            return ""
        self._log("commit", {"action": "open_pr", "branch": branch, "ok": True, "pr": url})
        return url

    def branch_url(self, branch: str) -> str:
        return f"{self.web_url}/{self.github.push_repo}/tree/{branch}"

    def location(self, branch: str) -> str:
        local = super().location(branch)
        if self.pushed == branch:
            return f"{self.branch_url(branch)} (also {local})"
        return f"{local}; not on GitHub yet (see the push event)"

    def comment_issue(self, issue: int, body: str) -> None:
        try:
            token, _source = find_token(self.config)
            with self._api(token) as api:
                api.comment(RepoRef.parse(self.github.upstream), issue, body)
            self._log("commit", {"action": "comment_issue", "issue": issue, "ok": True})
        except GitHubError as exc:
            self._log("commit", {"action": "comment_issue", "issue": issue, "ok": False, "message": str(exc)})

