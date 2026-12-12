"""Control screen (SPEC §15, AC-16.1–16.6): endpoints, loopback-only rules, New run."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from factory.dashboard import app as dash
from factory.dashboard.app import DashboardContext, create_app
from factory.models import AnswerRecord, QuestionRecord

from tests.gitfix import init_repo
from tests.report_helpers import at, finished_run

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def ui_source(*names: str) -> str:
    """The React dashboard's source under frontend/src (the page is built from it, §23.18)."""
    paths = [FRONTEND / "src" / n for n in names] or sorted((FRONTEND / "src").rglob("*.ts*"))
    return "\n".join(p.read_text(encoding="utf-8") for p in paths)
CONFIG = """team: agent-grid
home: {home}
providers:
  groq:
    type: openai
    base_url: http://x
    api_key_env: FACTORY_TEST_DASH_KEY
models:
  m: {{provider: groq, id: x, context: 1000}}
default:
  model: m
"""


class FakeProc:
    def __init__(self, code: int | None = None):
        self.code = code

    def poll(self) -> int | None:
        return self.code


class Recorder:
    def __init__(self, proc: FakeProc | None = None):
        self.calls: list[tuple[list[str], Path, Path]] = []
        self.envs: list[dict[str, str]] = []
        self.proc = proc or FakeProc()

    def __call__(self, argv: list[str], log: Path, cwd: Path, env: dict[str, str]) -> FakeProc:
        self.calls.append((argv, log, cwd))
        self.envs.append(env)
        return self.proc


@pytest.fixture
def setup(tmp_path: Path):
    home = tmp_path / "home"
    store = finished_run(home)
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(CONFIG.format(home=home), encoding="utf-8")
    launcher = Recorder()
    ctx = DashboardContext(home=home, config_path=cfg, cwd=tmp_path, port=PORT, launcher=launcher,
                           secrets_path=tmp_path / "secrets.env")
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 50000))
    return ctx, client, store, launcher


def _ask(store, qid: str = "Q1") -> None:
    record = QuestionRecord(id=qid, asked_at=at(0), station="analyst", question="Which colour?",
                            options=["Blue", "Red"], default="Blue", deadline=at(600))
    with open(store.questions_jsonl, "a", encoding="utf-8") as f:
        f.write(record.model_dump_json() + "\n")


# --- read endpoints ----------------------------------------------------------


def test_pages_serve_the_react_build_or_say_how_to_build(setup, tmp_path: Path) -> None:
    ctx, _, _, _ = setup
    ctx.static_dir = tmp_path / "ui"
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 50000))
    for path in ("/", "/report"):  # not built yet: a 503 page with the build commands
        resp = client.get(path)
        assert resp.status_code == 503 and "npm --prefix frontend run build" in resp.text
    (ctx.static_dir / "assets").mkdir(parents=True)
    (ctx.static_dir / "index.html").write_text("<title>Factory control screen</title>", encoding="utf-8")
    (ctx.static_dir / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    for path in ("/", "/report"):  # one page for every view
        resp = client.get(path)
        assert resp.status_code == 200 and "Factory control screen" in resp.text
    assert client.get("/static/assets/app.js").text == "console.log(1)"


def test_state_and_runs(setup) -> None:
    _, client, store, _ = setup
    state = client.get("/api/state").json()
    assert state["run_id"] == store.run_id and state["phase"] == "done"
    runs = client.get("/api/runs").json()
    assert runs["default"] == store.run_id and runs["runs"][0]["phase"] == "done"


def test_status_text(setup) -> None:
    _, client, store, _ = setup
    assert client.get("/api/status").text == ""
    Path(store.status_md).write_text("# status · team agent-grid · 09:00\n", encoding="utf-8")
    assert client.get("/api/status").text.startswith("# status")


def test_unknown_or_bad_run_is_404(setup) -> None:
    _, client, _, _ = setup
    assert client.get("/api/state", params={"run": "../../etc"}).status_code == 404
    assert client.get("/api/state", params={"run": "20261212-090000-nope-0000"}).status_code == 404


def test_events_paging_skips_half_written_line(setup) -> None:
    _, client, store, _ = setup
    first = client.get("/api/events", params={"after": 0}).json()
    total = first["total"]
    assert first["next"] == total and len(first["events"]) == total
    with open(store.events_jsonl, "a", encoding="utf-8") as f:
        f.write('{"ts":"2026')  # writer mid-line
    again = client.get("/api/events", params={"after": total}).json()
    assert again["events"] == [] and again["next"] == total
    with open(store.events_jsonl, "a", encoding="utf-8") as f:
        f.write('-12-12T09:20:00Z","run_id":"x","type":"commit"}\n')
    last = client.get("/api/events", params={"after": total}).json()
    assert [e["type"] for e in last["events"]] == ["commit"] and last["next"] == total + 1


def test_questions_and_answer(setup) -> None:
    _, client, store, _ = setup
    _ask(store)
    assert [q["id"] for q in client.get("/api/questions").json()] == ["Q1"]
    resp = client.post("/api/answer", json={"id": "Q1", "answer": " red "})
    assert resp.status_code == 200 and resp.json()["answer"] == "Red"
    line = Path(store.answers_jsonl).read_text(encoding="utf-8").splitlines()[0]
    assert AnswerRecord.model_validate_json(line).by == "operator"
    assert client.get("/api/questions").json() == []
    again = client.post("/api/answer", json={"id": "Q1", "answer": "Blue"})
    assert again.status_code == 400 and "not an open question" in again.json()["detail"]
    assert client.post("/api/answer", json={"id": "Q9", "answer": "x"}).status_code == 400


def test_stop_writes_stop_file(setup) -> None:
    _, client, store, _ = setup
    assert client.post("/api/stop", json={}).status_code == 200
    assert Path(store.stop_file).is_file()


def test_screenshots_listed_and_traversal_refused(setup) -> None:
    _, client, store, _ = setup
    (Path(store.screenshots_dir) / "pricing-phone.png").write_bytes(b"\x89PNG")
    (Path(store.run_dir) / "secret.png").write_bytes(b"x")
    assert client.get("/api/screenshots").json() == ["pricing-phone.png"]
    assert client.get("/screenshots/pricing-phone.png").content == b"\x89PNG"
    assert client.get("/screenshots/..%2Fsecret.png").status_code == 404
    assert client.get("/screenshots/state.json").status_code == 404


def test_report_endpoint_with_compare(setup) -> None:
    ctx, client, store, _ = setup
    other = finished_run(ctx.home, "20261213-090000-pricing-b3f9")
    data = client.get("/api/report", params={"run": store.run_id}).json()
    assert data["report"]["where"]["long_tasks"][0]["id"] == "T2" and data["compare"] == []
    both = client.get("/api/report", params={"run": store.run_id, "compare": other.run_id}).json()
    assert [r["run_id"] for r in both["compare"]] == [store.run_id, other.run_id]


def test_dashboard_never_writes_run_state(setup) -> None:
    _, client, store, _ = setup
    before = Path(store.state_json).read_bytes()
    for path in ("/api/state", "/api/status", "/api/events", "/api/questions", "/api/report", "/api/runs"):
        client.get(path)
    assert Path(store.state_json).read_bytes() == before
    assert not Path(store.report_json).exists()


# --- loopback-only rules -------------------------------------------------------


def test_foreign_host_header_refused(setup) -> None:
    ctx, _, _, _ = setup
    evil = TestClient(create_app(ctx), base_url=f"http://evil.example:{PORT}", client=("127.0.0.1", 1))
    assert evil.get("/api/state").status_code == 403
    assert TestClient(create_app(ctx), base_url=f"http://localhost:{PORT}").get("/api/state").status_code == 200


def test_post_rules(setup) -> None:
    ctx, client, store, _ = setup
    assert client.post("/api/stop", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/stop", content="{}", headers={"Content-Type": "text/plain"}).status_code == 403
    remote = TestClient(create_app(ctx), base_url=BASE, client=("10.0.0.5", 1))
    assert remote.post("/api/stop", json={}).status_code == 403
    assert not Path(store.stop_file).exists()
    assert client.post("/api/stop", json={}, headers={"Origin": BASE}).status_code == 200


def test_serve_binds_loopback(setup) -> None:
    ctx, _, _, _ = setup
    server = dash.make_server(ctx)
    assert server.config.host == "127.0.0.1" and server.config.port == PORT


# --- New run (AC-16.4) ---------------------------------------------------------


def _new_run(client: TestClient, repo: Path | str, ticket: str = "# Add subtract\n\nDo it.\n",
             **extra: Any):
    return client.post("/api/runs", json={"ticket_text": ticket, "repo_path": str(repo), **extra})


def test_new_run_starts_factory_run_with_same_config(setup, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x = 1\n"})
    resp = _new_run(client, repo)
    assert resp.status_code == 200, resp.text
    launch_id = resp.json()["launch_id"]
    argv, log, cwd = launcher.calls[0]
    ticket = ctx.home / "launches" / launch_id / "ticket.md"
    assert ticket.read_text(encoding="utf-8").startswith("# Add subtract")
    assert argv[1:] == ["-m", "factory.cli", "run", "--ticket", str(ticket), "--repo", str(repo.resolve()),
                        "--config", str(ctx.config_path), "--no-dashboard",
                        "--run-id-file", str(ticket.parent / "run_id")]
    assert cwd == ctx.cwd and log == ticket.parent / "launch.log"
    assert client.get(f"/api/launch/{launch_id}").json()["status"] == "starting"
    (ticket.parent / "run_id").write_text("20261214-100000-add-subtrac-beef\n", encoding="utf-8")
    started = client.get(f"/api/launch/{launch_id}").json()
    assert started["status"] == "started" and started["run_id"] == "20261214-100000-add-subtrac-beef"
    assert client.get("/api/launch/000000000000").status_code == 404


def test_new_run_refuses_missing_api_key(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, client, _, launcher = setup
    monkeypatch.delenv("FACTORY_TEST_DASH_KEY", raising=False)
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x = 1\n"})
    resp = _new_run(client, repo)
    assert resp.status_code == 400
    assert "FACTORY_TEST_DASH_KEY is not set in the terminal that started the dashboard" in resp.json()["detail"]
    assert launcher.calls == []


@pytest.mark.parametrize("ticket, repo_kind, message", [
    ("   ", "git", "ticket is empty"),
    ("x" * 100_001, "git", "larger than"),
    ("# T\n", "plain", "not a git repository"),
    ("# T\n", "file", "already has files"),
])
def test_new_run_input_checks(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                              ticket: str, repo_kind: str, message: str) -> None:
    _, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo = tmp_path / "target"
    if repo_kind == "git":
        init_repo(repo, {"a.py": "x\n"})
    elif repo_kind == "plain":
        repo.mkdir()
        (repo / "a.py").write_text("x\n", encoding="utf-8")
    else:
        repo.write_text("not a dir", encoding="utf-8")
        resp = _new_run(client, repo, ticket, create_project=True)
        assert resp.status_code in (400, 422) and launcher.calls == []
        return
    resp = _new_run(client, repo, ticket)
    assert resp.status_code in (400, 422)
    assert message in json.dumps(resp.json())
    assert launcher.calls == []


def test_launch_that_exits_early_shows_log(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    launcher.proc = FakeProc(code=2)
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x\n"})
    launch_id = _new_run(client, repo).json()["launch_id"]
    (ctx.home / "launches" / launch_id / "launch.log").write_text("config error\n", encoding="utf-8")
    status = client.get(f"/api/launch/{launch_id}").json()
    assert status["status"] == "exited" and status["returncode"] == 2 and "config error" in status["log_tail"]


# --- Create new project here -----------------------------------------------------


def _log(repo: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True, text=True, check=True)
    return out.stdout.splitlines()


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_missing_or_empty_folder_offers_create(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               kind: str) -> None:
    _, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo = tmp_path / "new" / "project"
    if kind == "empty":
        repo.mkdir(parents=True)
    resp = _new_run(client, repo)
    assert resp.status_code == 400
    assert resp.json()["detail"]["can_create"] is True
    assert launcher.calls == [] and (repo.exists() == (kind == "empty"))

    ok = _new_run(client, repo, create_project=True)
    assert ok.status_code == 200, ok.text
    assert (repo / ".git").is_dir()
    assert _log(repo) == ["Initial commit"]
    assert [p.name for p in repo.iterdir()] == [".git"]  # empty commit: no files added
    assert launcher.calls[0][0][launcher.calls[0][0].index("--repo") + 1] == str(repo.resolve())


@pytest.mark.parametrize("entry", ["a.py", ".hidden"])
def test_create_never_touches_a_folder_with_files(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  entry: str) -> None:
    _, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo = tmp_path / "busy"
    repo.mkdir()
    (repo / entry).write_text("keep me\n", encoding="utf-8")
    resp = _new_run(client, repo, create_project=True)
    assert resp.status_code == 400 and "already has files" in resp.json()["detail"]
    assert not (repo / ".git").exists() and launcher.calls == []
    assert (repo / entry).read_text(encoding="utf-8") == "keep me\n"


def test_create_checks_keys_before_creating_anything(setup, tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    _, client, _, launcher = setup
    monkeypatch.delenv("FACTORY_TEST_DASH_KEY", raising=False)
    repo = tmp_path / "fresh"
    resp = _new_run(client, repo, create_project=True)
    assert resp.status_code == 400 and "FACTORY_TEST_DASH_KEY" in resp.json()["detail"]
    assert not repo.exists() and launcher.calls == []


def test_create_on_existing_git_repo_refused(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo = tmp_path / "target"
    init_repo(repo, {"a.py": "x\n"})
    resp = _new_run(client, repo, create_project=True)
    assert resp.status_code == 400 and launcher.calls == []
    assert _log(repo) == ["init"]



# --- repo path check while typing (§23.9) ------------------------------------------------


def _check(client: TestClient, path: Path | str) -> dict:
    resp = client.get("/api/repo-check", params={"path": str(path)})
    assert resp.status_code == 200
    return resp.json()


def test_repo_check_states(setup, tmp_path: Path) -> None:
    _, client, _, _ = setup
    assert _check(client, "")["state"] == "blank"
    missing = _check(client, tmp_path / "nope")
    assert missing["state"] == "missing" and "new project will be created" in missing["message"]
    (tmp_path / "empty").mkdir()
    assert _check(client, tmp_path / "empty")["state"] == "empty"
    repo = tmp_path / "repo"
    init_repo(repo, {"a.py": "x\n", "b.py": "y\n", "pkg/c.py": "z\n"})
    git = _check(client, repo)
    assert git == {"path": str(repo.resolve()), "files": 3, "state": "git", "message": "existing repo, 3 files"}
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("hi\n")
    not_git = _check(client, plain)
    assert not_git["state"] == "not_git" and "not a git repository" in not_git["message"]
    (tmp_path / "file.txt").write_text("x")
    assert _check(client, tmp_path / "file.txt")["state"] == "not_dir"
    assert _check(client, "target")["path"] == str((tmp_path / "target").resolve())  # relative to cwd


def test_repo_check_never_runs_the_repos_fsmonitor(setup, tmp_path: Path) -> None:
    _, client, _, _ = setup
    repo = tmp_path / "repo"
    init_repo(repo, {"a.py": "x\n"})
    marker = tmp_path / "pwned"
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", f"touch {marker}; false"], check=True)
    assert _check(client, repo)["files"] == 1
    assert not marker.exists()


def test_new_run_page_checks_the_path_as_you_type() -> None:
    src = ui_source("views/NewRunView.tsx")
    assert '"/api/repo-check?"' in src and "}, 400);" in src
    assert 'r.state === "missing" || r.state === "empty"' in src  # offers "Create new project here"


def test_events_can_be_copied_shown_or_all() -> None:
    src = ui_source("views/LiveView.tsx")
    assert ">Copy shown<" in src and ">Copy all<" in src
    assert "eventLine(e, true)" in src and "allEvents(run)" in src
    ui = ui_source("ui.tsx")  # Clipboard API, and a fallback where the browser denies it
    assert "navigator.clipboard.writeText" in ui and 'execCommand("copy")' in ui


@pytest.mark.skipif(shutil.which("node") is None or not (FRONTEND / "node_modules" / ".bin" / "tsc").exists(),
                    reason="node or frontend/node_modules missing (npm --prefix frontend ci)")
def test_ui_type_checks() -> None:
    """The dashboard UI compiles (tsc --noEmit, as `npm run build` does first)."""
    tsc = FRONTEND / "node_modules" / ".bin" / ("tsc.cmd" if sys.platform == "win32" else "tsc")
    result = subprocess.run([str(tsc), "--noEmit", "-p", str(FRONTEND)],
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ticket_endpoint_shows_what_the_run_solves(setup) -> None:
    """The Live view's Problem statement card (§23.29): ticket without intake's footer, then criteria."""
    _, client, store, _ = setup
    assert client.get("/api/ticket").json() == {"ticket": "", "criteria": []}
    Path(store.ticket_md).write_text(
        "Build a local Todo app.\nJSON API: GET /api/tasks.\n\n\n---\nsource: file\nsource_ref: /tmp/t.md\n"
        "received_at: 2026-12-11T15:40:23+00:00\n---\n", encoding="utf-8")
    assert client.get("/api/ticket").json() == {"ticket": "Build a local Todo app.\nJSON API: GET /api/tasks.",
                                                "criteria": []}
    Path(store.acceptance_json).write_text(json.dumps({"criteria": [
        {"id": "AC-1", "statement": "GET /api/tasks returns a list", "type": "api",
         "source_quote": "GET /api/tasks", "how_to_verify": "call it"},
        {"id": "AC-0", "statement": "Existing behaviour keeps working", "type": "non_functional",
         "source_quote": None, "how_to_verify": "baseline"}]}), encoding="utf-8")
    assert client.get("/api/ticket").json()["criteria"] == [
        {"id": "AC-1", "type": "api", "statement": "GET /api/tasks returns a list"}]
    Path(store.acceptance_json).write_text("{not json", encoding="utf-8")
    assert client.get("/api/ticket").json()["criteria"] == []


def test_qa_endpoint_serves_the_latest_pass(setup) -> None:
    """The Live view's QA verification card (§23.30)."""
    from factory.models import QAEvidence, QAReport, QAVerdict

    _, client, store, _ = setup
    assert client.get("/api/qa").json() is None
    qa_dir = Path(store.run_dir) / "qa"
    qa_dir.mkdir()
    ev = QAEvidence(id="E1", action="call_function", criterion="AC-1", expect="2", request="calc.subtract(5, 3)",
                    output="returned 2 (int)")
    for n, verdict in ((1, "fail"), (2, "pass"), (10, "pass")):
        report = QAReport(cycle=n, evidence=[ev], results=[QAVerdict(id="AC-1", verdict=verdict, evidence=["E1"],
                                                                     expected="2", observed="returned 2 (int)")])
        (qa_dir / f"qa-{n}.json").write_text(report.model_dump_json(), encoding="utf-8")
    body = client.get("/api/qa").json()
    assert body["cycle"] == 10 and body["results"][0]["verdict"] == "pass"
    assert body["evidence"][0]["expect"] == "2"


def test_task_detail_explains_a_task_that_changed_nothing(setup) -> None:
    """Live run 20261211-234650: T1 built the whole app, T2's Builder changed nothing twice and
    T2 failed with the misleading 'gate never passed'; the page now says why (§23.31)."""
    _, client, store, _ = setup
    state = store.load_state()
    t = state.tasks[0]
    state.tasks = [t.model_copy(update={"status": "failed", "builder_runs": 2, "reason": None}),
                   state.tasks[1].model_copy(update={"status": "skipped", "reason": None})]
    store.save_state(state)
    plan = {"tasks": [{"id": t.id, "title": t.title, "kind": "feature", "description": "Add the API routes",
                       "files_hint": ["app.py"], "depends_on": [], "covers": ["AC-1"], "check": "test",
                       "parallel_safe": False},
                      {"id": state.tasks[1].id, "title": "html", "kind": "feature", "description": "HTML",
                       "files_hint": [], "depends_on": [t.id], "covers": ["AC-2"], "check": "test",
                       "parallel_safe": False}]}
    Path(store.plan_json).write_text(json.dumps(plan), encoding="utf-8")
    for n in (1, 2):
        path = store.builder_report_json(t.id, n)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"status": "done", "summary": "already complete", "files_changed": [],
                                    "tests_added": [], "checks_run": [], "notes": "no changes needed"}))
    body = client.get("/api/task", params={"id": t.id}).json()
    assert body["plan"]["description"] == "Add the API routes"
    assert [(r["n"], r["files_changed"], r["gate"]) for r in body["runs"]] == [(1, [], None), (2, [], None)]
    assert body["task"]["reason"].startswith("the Builder changed no files in 2 run(s)")
    tasks = client.get("/api/state").json()["tasks"]
    assert tasks[0]["reason"].startswith("the Builder changed no files")
    assert tasks[1]["reason"] == f"skipped: depends on {t.id} (failed)"
    assert client.get("/api/task", params={"id": "T99"}).status_code == 404
    assert client.get("/api/task", params={"id": "../etc"}).status_code == 422


def test_bugs_endpoint_serves_the_bug_book(setup) -> None:
    """The Live view's Bugs board (§11.9)."""
    from datetime import datetime, timezone

    from factory.models import Bug, BugBook, BugEvent

    _, client, store, _ = setup
    assert client.get("/api/bugs").json() == {"bugs": []}
    bug = Bug(id="BUG-1", criterion="AC-2", title="blank title", expected="HTTP 400", actual="HTTP 201",
              status="fixed", task="T5",
              history=[BugEvent(ts=datetime.now(timezone.utc), who="qa", action="filed", note="E3")])
    (Path(store.run_dir) / "bugs.json").write_text(BugBook(bugs=[bug]).model_dump_json(), encoding="utf-8")
    body = client.get("/api/bugs").json()
    assert body["bugs"][0]["status"] == "fixed" and body["bugs"][0]["history"][0]["who"] == "qa"
    (Path(store.run_dir) / "bugs.json").write_text("{broken", encoding="utf-8")
    assert client.get("/api/bugs").json() == {"bugs": []}


def test_a_github_repo_is_accepted_and_passed_to_factory_run(setup, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """§23.46: the New run form takes https://github.com/owner/repo (or owner/repo when no such
    local folder exists); `factory run --repo` forks and clones it."""
    _, client, _, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    check = _check(client, "https://github.com/acme/shop")
    assert check["state"] == "github" and "acme/shop" in check["message"]
    (tmp_path / "acme" / "local").mkdir(parents=True)
    assert _check(client, "acme/local")["state"] != "github"  # a local folder wins
    resp = _new_run(client, "https://github.com/acme/shop")
    assert resp.status_code == 200, resp.text
    argv = launcher.calls[0][0]
    assert argv[argv.index("--repo") + 1] == "acme/shop"
    refused = _new_run(client, "acme/shop", create_project=True)
    assert refused.status_code == 400 and "GitHub repo" in refused.json()["detail"]
