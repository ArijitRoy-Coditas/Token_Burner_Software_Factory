"""GitHub: fork, clone, push and pull request (SPEC §13, FR-17, §23.46).

No network: "GitHub" is a folder of bare repos reached over ``file://`` for git,
and an ``httpx.MockTransport`` for the REST API. Includes the token-handling
attack cases (§21): the token never reaches argv, a remote URL, ``.git/config``,
events or error text.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from factory import secrets
from factory.config import GitHubConfig
from factory.events import EventWriter, read_events
from factory.models import GitHubSource
from factory.sandbox.env import scrubbed_env
from factory.vcs import github as gh
from factory.vcs.github import (
    GitHubAPI,
    GitHubError,
    GitHubVCS,
    RepoRef,
    git_auth_env,
    is_github_source,
    parse_issue,
    parse_repo,
    read_marker,
    setup_source,
    ticket_from_issue,
)

from tests.gitfix import git, init_repo
from tests.report_helpers import make_store

TOKEN = "ghp_" + "Z" * 36


# --- parsing --------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "acme/shop", "https://github.com/acme/shop", "https://github.com/acme/shop.git", "github.com/acme/shop/",
    "git@github.com:acme/shop.git", "https://github.com/acme/shop/issues/12", "https://github.com/acme/shop/tree/main",
])
def test_parse_repo_forms(text: str) -> None:
    assert parse_repo(text) == RepoRef("acme", "shop")


@pytest.mark.parametrize("text", ["", "shop", "https://gitlab.com/acme/shop", "acme/../x", "a/b/c", "../.."])
def test_parse_repo_rejects(text: str) -> None:
    with pytest.raises(GitHubError):
        parse_repo(text)


def test_parse_issue_and_local_paths_win(tmp_path: Path) -> None:
    assert parse_issue("80") == (None, 80) and parse_issue("#7") == (None, 7)
    assert parse_issue("https://github.com/acme/shop/issues/80") == (RepoRef("acme", "shop"), 80)
    with pytest.raises(GitHubError):
        parse_issue("eighty")
    (tmp_path / "acme" / "shop").mkdir(parents=True)
    assert not is_github_source("acme/shop", cwd=tmp_path)  # an existing local folder is local
    assert is_github_source("acme/other", cwd=tmp_path) and is_github_source("https://github.com/acme/shop")


# --- token lookup ---------------------------------------------------------------------


def _no_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FACTORY_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    secrets.clear_file_values()


def test_token_order_configured_then_env_then_gh_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_tokens(monkeypatch)
    calls: list[list[str]] = []

    def run(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="gho_" + "c" * 36 + "\n", stderr="")

    which = lambda name: "/usr/bin/gh"  # noqa: E731
    assert secrets.github_token(["FACTORY_GH_TOKEN"], which=which, run=run) == ("gho_" + "c" * 36, "gh auth token")
    assert calls == [["/usr/bin/gh", "auth", "token"]]
    assert "gho_" + "c" * 36 in secrets.redaction_values()  # a token from gh is redacted too
    monkeypatch.setenv("GH_TOKEN", "env-token-123456")
    assert secrets.github_token(["FACTORY_GH_TOKEN"], which=which, run=run) == ("env-token-123456", "GH_TOKEN")
    monkeypatch.setenv("FACTORY_GH_TOKEN", "configured-token-123")
    assert secrets.github_token(["FACTORY_GH_TOKEN"], which=which, run=run)[1] == "FACTORY_GH_TOKEN"


@pytest.mark.parametrize("returncode,stdout", [(1, "x"), (0, ""), (0, "two words")])
def test_gh_cli_without_a_usable_token_gives_none(monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str) -> None:
    _no_tokens(monkeypatch)
    run = lambda argv, **kw: subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")  # noqa: E731
    assert secrets.github_token([], which=lambda n: "/usr/bin/gh", run=run) is None
    assert secrets.github_token([], which=lambda n: None) is None
    with pytest.raises(GitHubError, match="gh auth login"):
        monkeypatch.setattr(secrets.shutil, "which", lambda n: None)
        gh.find_token(GitHubConfig())


def test_git_auth_env_carries_the_token_only_as_a_header() -> None:
    env = git_auth_env(TOKEN)
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
    assert TOKEN not in json.dumps(env)  # base64, and only in the env of one git process
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_agent_env_never_has_github_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    assert TOKEN not in json.dumps(scrubbed_env(tmp_path / "home"))


# --- REST API -------------------------------------------------------------------------


class FakeGitHub:
    """The REST calls the factory makes, over a folder of bare repos (``root/<owner>/<repo>.git``)."""

    def __init__(self, root: Path, login: str = "me"):
        self.root, self.login = root, login
        self.calls: list[tuple[str, str, Any]] = []
        self.prs: list[dict[str, Any]] = []
        self.branch_misses = 1  # the fork's branch is missing on the first poll

    def bare(self, full_name: str) -> Path:
        return self.root / f"{full_name}.git"

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, body))
        parts = path.strip("/").split("/")
        if path == "/user":
            return httpx.Response(200, json={"login": self.login})
        if parts[0] == "repos" and len(parts) == 3 and request.method == "GET":
            full = f"{parts[1]}/{parts[2]}"
            if not self.bare(full).is_dir():
                return httpx.Response(404, json={"message": "Not Found"})
            push = parts[1] == self.login
            return httpx.Response(200, json={"full_name": full, "default_branch": "main",
                                             "permissions": {"push": push}})
        if parts[-1] == "forks":
            fork = f"{self.login}/{parts[2]}"
            if not self.bare(fork).exists():
                subprocess.run(["git", "clone", "-q", "--bare", str(self.bare(f"{parts[1]}/{parts[2]}")),
                                str(self.bare(fork))], check=True)
            return httpx.Response(202, json={"full_name": fork})
        if "branches" in parts:
            if self.branch_misses:
                self.branch_misses -= 1
                return httpx.Response(404, json={"message": "Branch not found"})
            return httpx.Response(200, json={"name": parts[-1]})
        if parts[-1] == "merge-upstream":
            return httpx.Response(200, json={"merge_type": "fast-forward"})
        if parts[-1] == "pulls" and request.method == "POST":
            if any(p["head"] == body["head"] for p in self.prs):
                return httpx.Response(422, json={"message": "Validation Failed",
                                                 "errors": [{"message": "A pull request already exists"}]})
            pr = {**body, "html_url": f"https://github.com/{parts[1]}/{parts[2]}/pull/{len(self.prs) + 1}"}
            self.prs.append(pr)
            return httpx.Response(201, json=pr)
        if parts[-1] == "pulls" and request.method == "GET":
            return httpx.Response(200, json=[p for p in self.prs if request.url.params["head"].endswith(p["head"])])
        if len(parts) >= 2 and parts[-2] == "issues":
            return httpx.Response(200, json={"title": "Show defaults in --help", "body": "Print `20`."})
        if parts[-1] == "comments":
            return httpx.Response(201, json={})
        return httpx.Response(500, json={"message": f"unexpected {request.method} {path} token={TOKEN}"})

    def api(self, token: str = TOKEN) -> GitHubAPI:
        return GitHubAPI(token, transport=httpx.MockTransport(self.handler), sleep=lambda s: None)


@pytest.fixture
def github(tmp_path: Path) -> FakeGitHub:
    fake = FakeGitHub(tmp_path / "gh")
    work = tmp_path / "upstream-work"
    init_repo(work, {"app.js": "module.exports = 1;\n", "README.md": "shop\n"})
    fake.bare("acme/shop").parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(fake.bare("acme/shop"))], check=True)
    (fake.root / "me").mkdir()
    return fake


def test_api_errors_are_redacted_and_never_echo_the_token(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    with github.api() as api, pytest.raises(GitHubError) as exc:
        api._call("GET", "/nowhere")
    assert "HTTP 500" in str(exc.value) and TOKEN not in str(exc.value)


def test_create_pr_returns_the_existing_one_on_422(github: FakeGitHub) -> None:
    with github.api() as api:
        first = api.create_pr(RepoRef("me", "shop"), head="factory/r1", base="main", title="t", body="b")
        again = api.create_pr(RepoRef("me", "shop"), head="factory/r1", base="main", title="t", body="b")
    assert first == again == "https://github.com/me/shop/pull/1"


def test_ticket_from_issue(github: FakeGitHub) -> None:
    with github.api() as api:
        text = ticket_from_issue(api, RepoRef("acme", "shop"), 80)
    assert text.startswith("# Show defaults in --help\n\nPrint `20`.")
    assert "https://github.com/acme/shop/issues/80" in text


# --- setup: fork + clone ---------------------------------------------------------------


def _setup(github: FakeGitHub, tmp_path: Path, **config: Any) -> tuple[Path, GitHubSource]:
    env = scrubbed_env(tmp_path / "sbx")
    with github.api() as api:
        return setup_source(RepoRef("acme", "shop"), GitHubConfig(**config), tmp_path / "home", env,
                            api=api, token=TOKEN, web_url=github.root.as_uri())


def test_setup_forks_waits_clones_and_records_the_marker(github: FakeGitHub, tmp_path: Path) -> None:
    path, source = _setup(github, tmp_path)
    assert path == tmp_path / "home" / "sources" / "acme__shop"
    assert source == GitHubSource(upstream="acme/shop", push_repo="me/shop", forked=True, base_branch="main",
                                  login="me")
    assert read_marker(path) == source
    assert (path / "app.js").is_file()
    assert [c[:2] for c in github.calls if "branches" in c[1]] == [("GET", "/repos/me/shop/branches/main")] * 2
    assert ("POST", "/repos/me/shop/merge-upstream", {"branch": "main"}) in github.calls  # a stale fork is synced
    config_text = (path / ".git" / "config").read_text(encoding="utf-8")
    assert TOKEN not in config_text and "extraheader" not in config_text  # never on disk
    assert git(path, "remote", "get-url", "upstream").stdout.strip().endswith("acme/shop.git")


def test_setup_again_fetches_the_newest_upstream(github: FakeGitHub, tmp_path: Path) -> None:
    path, _ = _setup(github, tmp_path)
    work = tmp_path / "upstream-work"
    (work / "new.js").write_text("// later\n", encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "later")
    git(work, "push", "-q", str(github.bare("acme/shop")), "main")
    path2, _ = _setup(github, tmp_path)
    assert path2 == path and (path / "new.js").is_file()


def test_own_repo_or_fork_false_needs_push_rights(github: FakeGitHub, tmp_path: Path) -> None:
    with pytest.raises(GitHubError, match="cannot push to acme/shop"):
        _setup(github, tmp_path, fork=False)
    github.login = "acme"  # you own it: no fork, push to it directly
    _, source = _setup(github, tmp_path / "own")
    assert (source.forked, source.push_repo) == (False, "acme/shop")
    assert not any(c[1].endswith("/forks") for c in github.calls)


# --- the run's VCS: push + PR ---------------------------------------------------------


def _vcs(github: FakeGitHub, tmp_path: Path, source: Path, marker: GitHubSource, **config: Any) -> GitHubVCS:
    store = make_store(tmp_path / "factory-home")
    vcs = GitHubVCS(store.run_id, store.repo_dir, scrubbed_env(tmp_path / "sbx"), github=marker,
                    config=GitHubConfig(**config), events=EventWriter(store.events_jsonl, store.run_id),
                    api_factory=lambda token: github.api(token), web_url=github.root.as_uri())
    vcs.setup(str(source))
    vcs.events_path = store.events_jsonl  # type: ignore[attr-defined]
    return vcs


def _commit_on_run_branch(vcs: GitHubVCS) -> None:
    (vcs.repo_dir / "feature.js").write_text("module.exports = 2;\n", encoding="utf-8")
    git(vcs.repo_dir, "add", "-A")
    git(vcs.repo_dir, "commit", "-q", "-m", "T1: feature")


def test_push_and_pr_to_the_fork(github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    path, marker = _setup(github, tmp_path)
    vcs = _vcs(github, tmp_path, path, marker)
    _commit_on_run_branch(vcs)
    vcs.push(vcs.run_branch)
    pushed = git(github.bare("me/shop"), "log", "--format=%s", "-1", vcs.run_branch).stdout.strip()
    assert pushed == "T1: feature"
    url = vcs.open_pr(vcs.run_branch, "factory: feature", "body")
    assert url == "https://github.com/me/shop/pull/1"
    assert github.prs[0]["head"] == vcs.run_branch and github.prs[0]["base"] == "main"
    assert git(path, "rev-parse", "--verify", "-q", vcs.run_branch).returncode == 0  # handed back locally too
    events = [e.detail for e in read_events(vcs.events_path) if e.type == "commit"]  # type: ignore[attr-defined]
    assert any(d.get("remote") == "me/shop" and d.get("ok") for d in events)
    assert TOKEN not in json.dumps(events)
    assert TOKEN not in (vcs.repo_dir / ".git" / "config").read_text(encoding="utf-8")
    assert vcs.location(vcs.run_branch).endswith(f"(also branch {vcs.run_branch} in {path} "
                                                 f"(review: git -C {path} diff HEAD...{vcs.run_branch}))")


def test_pr_to_upstream_names_the_fork_owner(github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    path, marker = _setup(github, tmp_path)
    vcs = _vcs(github, tmp_path, path, marker, pr_target="upstream")
    _commit_on_run_branch(vcs)
    vcs.push(vcs.run_branch)
    assert vcs.open_pr(vcs.run_branch, "t", "b") == "https://github.com/acme/shop/pull/1"
    assert github.prs[0]["head"] == f"me:{vcs.run_branch}"


def test_no_token_or_no_push_means_no_pr_and_the_run_goes_on(github: FakeGitHub, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    path, marker = _setup(github, tmp_path)
    vcs = _vcs(github, tmp_path, path, marker)
    _commit_on_run_branch(vcs)
    _no_tokens(monkeypatch)
    monkeypatch.setattr(secrets.shutil, "which", lambda n: None)
    vcs.push(vcs.run_branch)  # never raises
    assert vcs.open_pr(vcs.run_branch, "t", "b") == ""
    assert github.prs == []
    assert "not on GitHub yet" in vcs.location(vcs.run_branch)
    pushes = [e.detail for e in read_events(vcs.events_path)  # type: ignore[attr-defined]
              if e.type == "commit" and e.detail.get("remote")]
    assert pushes and not pushes[-1]["ok"] and "gh auth login" in pushes[-1]["message"]


def test_pr_target_none_pushes_only(github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    path, marker = _setup(github, tmp_path)
    vcs = _vcs(github, tmp_path, path, marker, pr_target="none")
    _commit_on_run_branch(vcs)
    vcs.push(vcs.run_branch)
    assert vcs.open_pr(vcs.run_branch, "t", "b") == "" and github.prs == []
    assert git(github.bare("me/shop"), "rev-parse", "--verify", "-q", vcs.run_branch).returncode == 0


# --- a whole run on a GitHub clone (FakeLLM) --------------------------------------------


def test_full_run_pushes_and_opens_a_pr(github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The e2e FakeLLM run on a clone made by setup_source: merged work is pushed to the
    fork and a PR is opened, through the orchestrator's normal end of run."""
    from factory.llm.client import LLMClient
    from factory.orchestrator import Orchestrator
    from tests.e2e_helpers import make_config, make_repo, make_ticket

    monkeypatch.setenv("GH_TOKEN", TOKEN)
    work = tmp_path / "py-upstream"
    make_repo(work)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(github.bare("acme/calc"))], check=True)
    env = scrubbed_env(tmp_path / "sbx")
    with github.api() as api:
        source, _ = setup_source(RepoRef("acme", "calc"), GitHubConfig(), tmp_path / "home", env,
                                 api=api, token=TOKEN, web_url=github.root.as_uri())
    monkeypatch.setattr(gh, "GitHubAPI", lambda token: github.api(token))
    config = make_config(tmp_path, "e2e")
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "t.md"), repo_source=source,
                                  skip_doctor=True)
        assert isinstance(orch.vcs, GitHubVCS)
        assert orch.run() == "done"
    branch = f"factory/{orch.store.run_id}"
    assert git(github.bare("me/calc"), "log", "--format=%s", "-1", branch).stdout.startswith("T1")
    assert orch.state.pr_url == "https://github.com/me/calc/pull/1"
    pr = github.prs[0]
    assert pr["title"] == "factory: Add subtract to the calculator" and "AC-1" in pr["body"]
