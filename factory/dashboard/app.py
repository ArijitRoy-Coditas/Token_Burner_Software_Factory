"""Control screen (SPEC §15, FR-16).

A FastAPI app serving a JSON API and one React page (built from ``frontend/``
into ``static/`` by ``npm run build``; ``/`` and ``/report`` both return its
``index.html`` and the page picks the view: live run, New run, Models, run
report). It only **reads** run files; the only writes are the
ones §15 allows: ``answers.jsonl`` (answer), ``STOP`` (stop), for the New run
form ``<home>/launches/<launch_id>/`` before it starts ``factory run`` as a
background process with the same config, and for the Models page factory.yaml
(validated, ``.bak`` kept; ``models_api.py``) and the secrets file (keys only,
mode 600; ``secrets.save_key``). Runs it starts get their keys from the secrets
file the dashboard loaded (``secrets.child_env``).

Always bound to 127.0.0.1. Every request must carry a loopback ``Host``
(``127.0.0.1:<port>`` or ``localhost:<port>``) so a DNS-rebinding page cannot
read it; every POST also needs a loopback client, a matching ``Origin`` when one
is sent, and a JSON body, so a cross-site form cannot start a run, answer or stop.
"""

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from factory import secrets
from factory.config import ConfigError, FactoryConfig, load_config, missing_env_vars
from factory.dashboard import models_api, result_api
from factory.events import complete_lines
from factory.gates.integrity import GitError, run_git, run_git_checked
from factory.questions import QuestionError, answer_open_question, open_questions
from factory.reporting.report import build_report, compare_runs, list_run_ids
from factory.runstore import RunStore, is_valid_run_id, run_is_live
from factory.sandbox.env import scrubbed_env
from factory.stations.intake import ticket_problem

HOST = "127.0.0.1"  # never configurable (AC-16.3, AC-16.4)
DEFAULT_PORT = 8765
PORT_ENV = "FACTORY_DASHBOARD_PORT"  # optional; the repo-root .env sets it for `uv run --env-file .env` and Vite
STATIC_DIR = Path(__file__).parent / "static"  # React build output (gitignored)
NOT_BUILT_PAGE = """<!doctype html><meta charset="utf-8"><title>Factory control screen</title>
<body style="font:15px/1.6 system-ui,sans-serif;max-width:640px;margin:10vh auto;padding:0 16px">
<h1>Factory control screen: UI not built</h1>
<p>The dashboard API is running, but the React page has not been built. From the repo root run:</p>
<pre style="background:#f1f5f9;padding:12px;border-radius:8px">npm --prefix frontend ci
npm --prefix frontend run build</pre>
<p>then reload this page.</p></body>"""
MAX_TICKET_BYTES = 100_000
RUN_INPUTS_FILE = "inputs.json"  # orchestrator.INPUTS_FILE: the ticket path and repo a run started from
LOG_TAIL_CHARS = 4000
EVENTS_PAGE = 500
TRANSCRIPT_PAGE = 300
_TRANSCRIPT_RE = re.compile(r"^(?P<role>[a-z_]+)-(?P<ident>[A-Za-z0-9][A-Za-z0-9_.-]*)-(?P<n>\d+)\.jsonl$")
LOOPBACK_CLIENTS = {"127.0.0.1", "::1"}
_SCREENSHOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.(png|jpe?g|webp)$")
_LAUNCH_RE = re.compile(r"^[0-9a-f]{12}$")

Launcher = Callable[[list[str], Path, Path, dict[str, str]], Any]  # (argv, log, cwd, env) -> Popen-like


def spawn_detached(argv: list[str], log_path: Path, cwd: Path, env: dict[str, str]) -> subprocess.Popen:
    """Start ``factory run`` in its own session (it outlives the dashboard). No
    shell; ``env`` is the dashboard's environment plus the secrets-file keys the
    config needs (``secrets.child_env``)."""
    with open(log_path, "ab") as log:
        return subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            cwd=cwd, env=env, start_new_session=True,
        )


def _llm_client(config: FactoryConfig):  # noqa: ANN202 - LLMClient (a context manager)
    from factory.llm.client import LLMClient

    return LLMClient(config)


@dataclass
class Launch:
    id: str
    dir: Path
    process: Any = None

    @property
    def run_id_file(self) -> Path:
        return self.dir / "run_id"

    @property
    def log(self) -> Path:
        return self.dir / "launch.log"


@dataclass
class DashboardContext:
    home: Path  # resolved factory_home
    config_path: Path  # absolute path of the factory.yaml the dashboard was started with
    cwd: Path  # working directory for child runs (config `home` is relative to it)
    default_run: str | None = None
    port: int = DEFAULT_PORT
    launcher: Launcher = spawn_detached
    launches: dict[str, Launch] = field(default_factory=dict)
    secrets_path: Path | None = None  # None = ~/.config/factory/secrets.env
    client_factory: Callable[[FactoryConfig], Any] = _llm_client  # Models "Test" ping and "Fetch models"
    config_lock: Any = field(default_factory=threading.Lock)
    model_tests: dict[str, dict[str, Any]] = field(default_factory=dict)  # last Test per model (this process)
    static_dir: Path = STATIC_DIR
    previews: dict[str, Any] = field(default_factory=dict)  # run id -> result_api.Preview (§23.34)

    @property
    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    @property
    def allowed_origins(self) -> set[str]:
        return {f"http://{h}" for h in self.allowed_hosts}


class AnswerBody(BaseModel):
    id: str
    answer: str
    run: str | None = None


class StopBody(BaseModel):
    run: str | None = None


class ResumeBody(BaseModel):
    run: str = Field(max_length=128)


class TestModelBody(BaseModel):
    model: str = Field(max_length=64)


class NewRunBody(BaseModel):
    ticket_text: Annotated[str, Field(max_length=4 * MAX_TICKET_BYTES)]  # hard cap; the byte check gives the message
    repo_path: Annotated[str, Field(max_length=4096)]
    create_project: bool = False  # "Create new project here": only for a missing or empty folder


def create_app(ctx: DashboardContext) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):  # noqa: ANN202
        yield
        result_api.stop_all(ctx.previews)  # never leave a delivered app running (§23.34)

    app = FastAPI(title="factory control screen", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):  # noqa: ANN001, ANN202
        problem = _request_problem(ctx, request)
        if problem:
            return JSONResponse({"detail": problem}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"  # pages and data always revalidate
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_body(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 echoes the rejected input back; a body can hold an API key.
        detail = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
                  for e in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    app.mount("/static", StaticFiles(directory=ctx.static_dir, check_dir=False), name="static")

    # --- pages: one React page; it reads the path and hash to pick the view ---

    @app.get("/")
    @app.get("/report")
    def page() -> Response:
        index = ctx.static_dir / "index.html"
        if not index.is_file():
            return HTMLResponse(NOT_BUILT_PAGE, status_code=503)
        return FileResponse(index, media_type="text/html")

    # --- §15 endpoints -------------------------------------------------

    @app.get("/api/runs")
    def runs() -> dict[str, Any]:
        rows = []
        for run_id in list_run_ids(ctx.home):
            try:
                state = RunStore(ctx.home, run_id).load_state()
            except (OSError, ValueError):
                continue
            rows.append({"run_id": run_id, "phase": state.phase,
                         "started_at": state.started_at.isoformat(),
                         "updated_at": state.updated_at.isoformat()})
        return {"runs": rows, "default": _default_run(ctx)}

    @app.get("/api/state")
    def state(run: str | None = None) -> dict[str, Any]:
        store = _store(ctx, run)
        data = json.loads(store.state_json.read_text(encoding="utf-8"))
        data["live"] = run_is_live(store)  # a `factory run` is working on it now (§23.14)
        fill_task_reasons(store, data.get("tasks", []), ctx.home)
        return data

    @app.get("/api/ticket")
    def ticket(run: str | None = None) -> dict[str, Any]:
        """What the run is solving: the ticket text and, once the Analyst wrote
        them, its acceptance criteria (§23.29)."""
        return run_ticket(_store(ctx, run))

    @app.get("/api/result")
    def result(run: str | None = None) -> dict[str, Any]:
        """What the run delivered (§23.34): where, what changed, how to run it."""
        return result_api.summary(_store(ctx, run), ctx.previews)

    @app.get("/api/result/file")
    def result_file(path: Annotated[str, Query(min_length=1, max_length=1024)],
                    run: str | None = None) -> dict[str, Any]:
        try:
            return result_api.file_view(_store(ctx, run), path)
        except result_api.ResultError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/result/download")
    def result_download(run: str | None = None) -> Response:
        store = _store(ctx, run)
        try:
            data = result_api.archive(store)
        except result_api.ResultError as exc:
            raise HTTPException(404, str(exc)) from exc
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{store.run_id}.zip"'})

    @app.post("/api/result/run")
    def result_run(body: StopBody) -> dict[str, Any]:
        try:
            return result_api.start_preview(_store(ctx, body.run), ctx.previews)
        except result_api.ResultError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/result/stop")
    def result_stop(body: StopBody) -> dict[str, Any]:
        return {"stopped": result_api.stop_preview(_store(ctx, body.run).run_id, ctx.previews)}

    @app.get("/api/bugs")
    def bugs(run: str | None = None) -> dict[str, Any]:
        """The run's bug book (§11.9): every bug, its status and its history."""
        from factory.models import BugBook

        path = Path(_store(ctx, run).run_dir) / "bugs.json"
        try:
            book = BugBook.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else BugBook()
        except (OSError, ValueError):
            book = BugBook()
        return book.model_dump(mode="json")

    @app.get("/api/qa")
    def qa(run: str | None = None) -> dict[str, Any] | None:
        """The latest QA pass (§23.30): verdicts and the evidence code recorded."""
        return latest_qa(_store(ctx, run))

    @app.get("/api/task")
    def task(id: Annotated[str, Query(pattern=r"^T\d{1,4}$")], run: str | None = None) -> dict[str, Any]:
        """One task's story (§23.31): plan, each builder run and its gate, reviews,
        what it changed, denied tools and errors, and its transcripts."""
        detail = task_detail(_store(ctx, run), id, ctx.home)
        if detail is None:
            raise HTTPException(404, "no such task")
        return detail

    @app.get("/api/status")
    def status(run: str | None = None) -> PlainTextResponse:
        store = _store(ctx, run)
        path = Path(store.status_md)
        return PlainTextResponse(path.read_text(encoding="utf-8") if path.exists() else "")

    @app.get("/api/events")
    def events(run: str | None = None, after: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
        store = _store(ctx, run)
        lines, total = complete_lines(store.events_jsonl, after)
        lines = lines[:EVENTS_PAGE]
        parsed = []
        for line in lines:
            try:
                parsed.append(json.loads(line))
            except ValueError:
                continue
        return {"events": parsed, "next": after + len(lines), "total": total}

    @app.get("/api/transcripts")
    def transcripts(run: str | None = None) -> list[dict[str, Any]]:
        """The run's agent transcripts, oldest change first (§23.15)."""
        store = _store(ctx, run)
        rows = []
        for path in Path(store.transcripts_dir).glob("*.jsonl"):
            match = _TRANSCRIPT_RE.match(path.name)
            if match is None or not path.is_file():
                continue
            stat = path.stat()
            rows.append({"name": path.name, "role": match["role"], "ident": match["ident"], "n": int(match["n"]),
                         "size": stat.st_size, "mtime": stat.st_mtime})
        return sorted(rows, key=lambda r: (r["mtime"], r["name"]))

    @app.get("/api/transcript")
    def transcript(name: Annotated[str, Query(max_length=200)], run: str | None = None,
                   after: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
        """Records of one transcript from line ``after`` (already redacted when written)."""
        store = _store(ctx, run)
        if _TRANSCRIPT_RE.match(name) is None:
            raise HTTPException(404, "no such transcript")
        path = Path(store.transcripts_dir) / name
        if not path.is_file():
            raise HTTPException(404, "no such transcript")
        lines, total = complete_lines(path, after)
        lines = lines[:TRANSCRIPT_PAGE]
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:
                records.append({"role": "unreadable", "content": line[:500]})
        return {"records": records, "next": after + len(lines), "total": total}

    @app.get("/api/questions")
    def questions(run: str | None = None) -> list[dict[str, Any]]:
        store = _store(ctx, run)
        return [q.model_dump(mode="json") for q in open_questions(store)]

    @app.post("/api/answer")
    def answer(body: AnswerBody) -> dict[str, str]:
        store = _store(ctx, body.run)
        try:
            recorded = answer_open_question(store, body.id, body.answer)
        except QuestionError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"id": body.id, "answer": recorded}

    @app.post("/api/stop")
    def stop(body: StopBody) -> dict[str, str]:
        store = _store(ctx, body.run)
        Path(store.stop_file).write_text("stop\n", encoding="utf-8")
        return {"run_id": store.run_id, "stop": "requested"}

    @app.post("/api/recheck")
    def recheck(body: ResumeBody) -> dict[str, str]:
        launch = recheck_run(ctx, body.run)
        return {"launch_id": launch.id}

    @app.post("/api/resume")
    def resume(body: ResumeBody) -> dict[str, str]:
        launch = resume_run(ctx, body.run)
        return {"launch_id": launch.id}

    @app.post("/api/rerun")
    def rerun(body: ResumeBody) -> dict[str, str]:
        launch = rerun_run(ctx, body.run)
        return {"launch_id": launch.id}

    @app.get("/api/screenshots")
    def screenshots(run: str | None = None) -> list[str]:
        store = _store(ctx, run)
        folder = Path(store.screenshots_dir)
        if not folder.is_dir():
            return []
        return sorted(p.name for p in folder.iterdir() if p.is_file() and _SCREENSHOT_RE.match(p.name))

    @app.get("/screenshots/{name}")
    def screenshot(name: str, run: str | None = None) -> FileResponse:
        store = _store(ctx, run)
        if not _SCREENSHOT_RE.match(name):
            raise HTTPException(404, "no such screenshot")
        folder = Path(store.screenshots_dir).resolve()
        path = (folder / name).resolve()
        if path.parent != folder or not path.is_file():
            raise HTTPException(404, "no such screenshot")
        return FileResponse(path)

    # --- run report (AC-16.5) ------------------------------------------

    @app.get("/api/report")
    def report(run: str | None = None, compare: str = "") -> dict[str, Any]:
        store = _store(ctx, run)
        result = build_report(store)
        ids = [r for r in compare.split(",") if r] if compare else []
        rows = compare_runs(ctx.home, [store.run_id, *[i for i in ids if i != store.run_id]])
        return {"report": result.model_dump(mode="json"),
                "compare": [r.model_dump(mode="json") for r in rows] if ids else []}

    # --- Models (§15 Models) --------------------------------------------

    @app.get("/api/models")
    def models_view() -> dict[str, Any]:
        secrets.load_file(ctx.secrets_path)  # pick up hand edits of the secrets file
        result = _models_call(lambda: models_api.view(ctx.config_path))
        for provider in result["providers"]:
            for model in provider["models"]:
                model["last_test"] = ctx.model_tests.get(model["name"])
        return result

    @app.post("/api/models/provider")
    def models_provider(body: models_api.ProviderIn) -> dict[str, Any]:
        with ctx.config_lock:
            result = _models_call(lambda: models_api.add_provider(ctx.config_path, body, ctx.secrets_path))
        _forget_tests(ctx, [*result["test"], *result["renamed"]])
        return result

    @app.post("/api/models/model")
    def models_edit(body: models_api.ModelEditIn) -> dict[str, Any]:
        with ctx.config_lock:
            result = _models_call(lambda: models_api.edit_model(ctx.config_path, body))
        _forget_tests(ctx, [body.model, result["model"]])
        return result

    @app.post("/api/models/delete-model")
    def models_delete(body: models_api.DeleteModelIn) -> dict[str, Any]:
        with ctx.config_lock:
            result = _models_call(lambda: models_api.delete_model(ctx.config_path, body))
        _forget_tests(ctx, result["deleted"])
        return result

    @app.post("/api/models/delete-provider")
    def models_delete_provider(body: models_api.DeleteProviderIn) -> dict[str, Any]:
        with ctx.config_lock:
            result = _models_call(lambda: models_api.delete_provider(ctx.config_path, body, ctx.secrets_path))
        _forget_tests(ctx, result["deleted"])
        return result

    @app.post("/api/models/assign")
    def models_assign(body: models_api.AssignIn) -> dict[str, Any]:
        with ctx.config_lock:
            return _models_call(lambda: models_api.assign(ctx.config_path, body))

    @app.post("/api/models/test")
    def models_test(body: TestModelBody) -> dict[str, Any]:
        result = _models_call(lambda: models_api.test_model(ctx.config_path, body.model, ctx.client_factory))
        ctx.model_tests[body.model] = {"ok": result["ok"], "detail": result["detail"]}
        return result

    @app.post("/api/models/fetch")
    def models_fetch(body: models_api.FetchIn) -> dict[str, Any]:
        return _models_call(lambda: models_api.fetch_models(ctx.config_path, body.provider, ctx.client_factory))

    # --- New run (AC-16.4) ---------------------------------------------

    @app.post("/api/runs")
    def new_run(body: NewRunBody) -> dict[str, str]:
        launch = start_run(ctx, body.ticket_text, body.repo_path, create_project=body.create_project)
        return {"launch_id": launch.id}

    @app.get("/api/repo-check")
    def repo_check(path: Annotated[str, Query(max_length=4096)] = "") -> dict[str, Any]:
        return inspect_repo_path(ctx, path)

    @app.get("/api/launch/{launch_id}")
    def launch_status(launch_id: str) -> dict[str, Any]:
        launch = ctx.launches.get(launch_id) if _LAUNCH_RE.match(launch_id) else None
        if launch is None:
            raise HTTPException(404, "no such launch")
        return describe_launch(launch)

    return app


def _forget_tests(ctx: DashboardContext, names: list[str]) -> None:
    """A changed, renamed or deleted model's last Test no longer says anything."""
    for name in names:
        ctx.model_tests.pop(name, None)


def _models_call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return fn()
    except models_api.ModelsError as exc:
        raise HTTPException(exc.status, {"errors": exc.errors}) from exc


# --- request checks ---------------------------------------------------------


def _request_problem(ctx: DashboardContext, request: Request) -> str | None:
    host = request.headers.get("host", "")
    if host not in ctx.allowed_hosts:
        return "the control screen only answers on 127.0.0.1"
    if request.method in ("GET", "HEAD"):
        return None
    client = request.client.host if request.client else ""
    if client not in LOOPBACK_CLIENTS:
        return "requests must come from this machine"
    origin = request.headers.get("origin")
    if origin is not None and origin not in ctx.allowed_origins:
        return "cross-site requests are refused"
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return "send JSON (Content-Type: application/json)"
    return None


def _default_run(ctx: DashboardContext) -> str | None:
    if ctx.default_run:
        return ctx.default_run
    ids = list_run_ids(ctx.home)
    return ids[0] if ids else None


TASK_TEXT_MAX = 1500
TASK_EVENTS_MAX = 15


def _json_or_none(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _clip(text: Any, n: int = TASK_TEXT_MAX) -> str:
    text = text if isinstance(text, str) else ""
    return text if len(text) <= n else text[: n - 1] + "…"


def task_detail(store: RunStore, task_id: str, home: Path) -> dict[str, Any] | None:
    """Everything the run recorded about one task, bounded for the page."""
    state = store.load_state()
    ts = next((t for t in state.tasks if t.id == task_id), None)
    if ts is None:
        return None
    plan = _json_or_none(Path(store.plan_json)) or {}
    planned = next((t for t in plan.get("tasks", []) if isinstance(t, dict) and t.get("id") == task_id), None)
    runs = []
    for n in range(1, max(ts.builder_runs, 0) + 1):
        report = _json_or_none(store.builder_report_json(task_id, n)) or {}
        gate = _json_or_none(store.task_gate_json(task_id, n))
        runs.append({
            "n": n,
            "status": report.get("status"), "summary": _clip(report.get("summary"), 800),
            "files_changed": report.get("files_changed", [])[:30], "notes": _clip(report.get("notes"), 800),
            "checks_run": report.get("checks_run", [])[:10],
            "gate": None if gate is None else {
                "passed": bool(gate.get("passed")),
                "checks": [{"name": c.get("name"), "passed": c.get("passed"),
                            "detail": _clip(c.get("output_tail"), 800)} for c in gate.get("checks", [])],
                "feedback": _clip(gate.get("feedback_for_builder")),
            },
        })
    reviews = []
    n = 1
    while (review := _json_or_none(store.review_json(task_id, n))) is not None:
        reviews.append({"n": n, "verdict": review.get("verdict"),
                        "issues": [{"severity": i.get("severity"), "file": i.get("file"),
                                    "message": _clip(i.get("message"), 400)} for i in review.get("issues", [])[:10]]})
        n += 1
    problems: list[dict[str, Any]] = []
    path = Path(store.events_jsonl)
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if f'"task":"{task_id}"' not in line.replace(" ", ""):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("task") == task_id and event.get("type") in ("tool_denied", "error", "retry"):
                problems.append({"ts": event.get("ts"), "type": event.get("type"), "role": event.get("role"),
                                 "detail": _clip(json.dumps(event.get("detail")), 400)})
    transcripts = sorted(p.name for p in Path(store.transcripts_dir).glob(f"*-{task_id}-*.jsonl")
                         if _TRANSCRIPT_RE.match(p.name))
    task = ts.model_dump(mode="json")
    if task.get("reason") is None and ts.status == "failed":
        task["reason"] = derived_reason(runs, reviews)
    return {"task": task, "plan": planned, "runs": runs, "reviews": reviews,
            "problems": problems[-TASK_EVENTS_MAX:], "transcripts": transcripts,
            "changes": _task_changes(store, ts.branch, ts.commit, home)}


def fill_task_reasons(store: RunStore, tasks: list[dict[str, Any]], home: Path) -> None:
    """Reasons for runs recorded before ``TaskState.reason`` (§23.31), in place."""
    plan = _json_or_none(Path(store.plan_json)) or {}
    deps = {t.get("id"): t.get("depends_on", []) for t in plan.get("tasks", []) if isinstance(t, dict)}
    status = {t.get("id"): t.get("status") for t in tasks}
    for t in tasks:
        if t.get("reason"):
            continue
        if t.get("status") == "failed":
            detail = task_detail(store, t["id"], home)
            t["reason"] = detail["task"]["reason"] if detail else None
        elif t.get("status") == "skipped":
            blocked = [f"{d} ({status[d]})" for d in deps.get(t["id"], []) if status.get(d) in ("failed", "skipped")]
            t["reason"] = "skipped: depends on " + ", ".join(blocked) if blocked else "skipped"


def derived_reason(runs: list[dict[str, Any]], reviews: list[dict[str, Any]]) -> str:
    """A failure reason from the run files, for runs recorded before ``TaskState.reason``."""
    if runs and all(r["gate"] is None for r in runs) and all(not r["files_changed"] for r in runs):
        return (f"the Builder changed no files in {len(runs)} run(s) (it reported the work as already done), "
                "and a task with no change cannot pass")
    last_gate = next((r["gate"] for r in reversed(runs) if r["gate"] is not None), None)
    if last_gate is not None and not last_gate["passed"]:
        failed = ", ".join(c["name"] for c in last_gate["checks"] if not c["passed"])
        return f"the task gate failed ({failed}): {last_gate['feedback'][:300]}"
    if reviews and reviews[-1]["verdict"] == "changes":
        return "the Reviewer still asked for changes after the last builder run"
    return "the gate never passed within the builder-run budget"


def _task_changes(store: RunStore, branch: str | None, commit: str | None, home: Path) -> str:
    """``git diff --stat`` of the task's work against where it started (bounded)."""
    if not commit:
        return ""
    repo = Path(store.repo_dir)
    env = scrubbed_env(home / "sandbox_home")
    try:
        base = run_git(repo, ["-c", "core.fsmonitor=false", "merge-base", f"factory/{store.run_id}",
                              branch or commit], env).stdout.strip()
        if base == commit:
            return "(no changes of its own: the task branch has no commit beyond where it started)"
        if not base:
            base = f"{commit}^"
        stat = run_git(repo, ["-c", "core.fsmonitor=false", "diff", "--stat", "--no-color", base, commit], env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return "\n".join(stat.stdout.splitlines()[-40:]) if stat.returncode == 0 else ""


def latest_qa(store: RunStore) -> dict[str, Any] | None:
    """qa/qa-<n>.json with the highest n, as JSON; None when QA has not run."""
    from factory.models import QAReport

    reports = sorted((Path(store.run_dir) / "qa").glob("qa-*.json"),
                     key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 0)
    if not reports:
        return None
    try:
        return QAReport.model_validate_json(reports[-1].read_text(encoding="utf-8")).model_dump(mode="json")
    except (OSError, ValueError):
        return None


def run_ticket(store: RunStore) -> dict[str, Any]:
    """The ticket body without intake's provenance footer (bounded), plus id, type
    and statement of each acceptance criterion when acceptance.json is valid."""
    path = Path(store.ticket_md)
    text = path.read_text(encoding="utf-8", errors="replace")[:MAX_TICKET_BYTES] if path.is_file() else ""
    criteria: list[dict[str, str]] = []
    acceptance = Path(store.acceptance_json)
    if acceptance.is_file():
        try:
            data = json.loads(acceptance.read_text(encoding="utf-8"))
            criteria = [{"id": str(c["id"]), "type": str(c["type"]), "statement": str(c["statement"])}
                        for c in data.get("criteria", []) if c.get("id") != "AC-0"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            criteria = []
    return {"ticket": ticket_problem(text).strip(), "criteria": criteria}


def _store(ctx: DashboardContext, run: str | None) -> RunStore:
    run_id = run or _default_run(ctx)
    if not run_id or not is_valid_run_id(run_id):
        raise HTTPException(404, "no such run")
    store = RunStore(ctx.home, run_id)
    if not Path(store.state_json).is_file():
        raise HTTPException(404, "no such run")
    return store


# --- New run ------------------------------------------------------------------


def _missing_keys_message(names: list[str]) -> str:
    verb = "is" if len(names) == 1 else "are"
    return (f"{', '.join(names)} {verb} not set in the terminal that started the dashboard "
            "or in the secrets file. Add the key on the Models page.")


def _can_create(repo: Path) -> bool:
    """A new project may be created only where nothing exists yet: a missing path
    or an empty directory. A folder with any entry (even hidden) never qualifies."""
    if not repo.exists() and not repo.is_symlink():
        return True
    return repo.is_dir() and not repo.is_symlink() and not any(repo.iterdir())


def _offer_create(message: str) -> HTTPException:
    return HTTPException(400, {"message": message, "can_create": True})


def resolve_repo_path(ctx: DashboardContext, raw: str) -> Path:
    repo = Path(raw.strip()).expanduser()
    if not repo.is_absolute():
        repo = ctx.cwd / repo
    return repo.resolve()


def count_tracked_files(repo: Path, home: Path) -> int | None:
    """``git ls-files`` count, or None if git cannot read the repo. ``core.fsmonitor``
    is forced off: a repo's own config must not run a command just because the
    operator typed its path."""
    env = scrubbed_env(home / "sandbox_home")
    try:
        proc = run_git(repo, ["-c", "core.fsmonitor=false", "ls-files", "-z"], env)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return sum(1 for f in proc.stdout.split("\0") if f)


def inspect_repo_path(ctx: DashboardContext, raw: str) -> dict[str, Any]:
    """What the New run form shows as the operator types a repo path:
    ``state`` is blank | missing | empty | git | not_git | not_dir."""
    if not raw.strip():
        return {"state": "blank", "path": "", "files": None, "message": ""}
    github = _github_repo(ctx, raw)
    if github:
        return {"state": "github", "path": raw.strip(), "files": None,
                "message": f"GitHub repo {github}: the run forks it (unless it is yours), clones it, pushes its "
                           "branch and opens a pull request."}
    repo = resolve_repo_path(ctx, raw)
    out: dict[str, Any] = {"path": str(repo), "files": None}
    if _can_create(repo):
        what = "does not exist" if not repo.exists() else "is an empty folder"
        out.update(state="missing" if not repo.exists() else "empty",
                   message=f"This folder {what}: a new project will be created here "
                           "(new folder, git init, one empty initial commit).")
    elif not repo.is_dir():
        out.update(state="not_dir", message=f"{repo} is not a folder.")
    elif not (repo / ".git").exists():
        out.update(state="not_git", message=f"{repo} has files but is not a git repository. "
                                            "Pick a git repo, or an empty folder for a new project.")
    else:
        files = count_tracked_files(repo, ctx.home)
        out.update(state="git", files=files,
                   message=f"existing repo, {files} files" if files is not None else "existing git repo")
    return out


def _github_repo(ctx: DashboardContext, raw: str) -> str | None:
    """``owner/repo`` when ``raw`` names a GitHub repo and no local folder (§23.46)."""
    from factory.vcs.github import GitHubError, is_github_source, parse_repo

    text = raw.strip()
    if not is_github_source(text, cwd=ctx.cwd):
        return None
    try:
        return parse_repo(text).full_name
    except GitHubError:
        return None


def check_new_run(ctx: DashboardContext, ticket_text: str, repo_path: str,
                  create_project: bool = False) -> tuple[Path | str, FactoryConfig]:
    """Validate a New run request; returns the resolved repo path and the config.
    Raises HTTPException(400).
    Creates nothing: a new project is made by ``init_new_project`` after every check passed."""
    if not ticket_text.strip():
        raise HTTPException(400, "the ticket is empty")
    if len(ticket_text.encode("utf-8")) > MAX_TICKET_BYTES:
        raise HTTPException(400, f"the ticket is larger than {MAX_TICKET_BYTES} bytes")
    if not repo_path.strip():
        raise HTTPException(400, "the repo path is empty")
    github = _github_repo(ctx, repo_path)
    if github:  # `factory run --repo owner/repo` forks and clones it (§23.46)
        if create_project:
            raise HTTPException(400, f"{github} is a GitHub repo; \"Create new project\" is for a local folder")
        return github, config_with_keys(ctx)
    repo = resolve_repo_path(ctx, repo_path)
    if _can_create(repo):
        if not create_project:
            what = "does not exist" if not repo.exists() else "is an empty folder"
            raise _offer_create(f"repo path {repo} {what}. Tick \"Create new project here\" to start "
                                "a new git project there.")
    elif create_project:
        raise HTTPException(400, f"repo path {repo} already has files in it; a new project is only "
                                 "created in a missing or empty folder")
    elif not repo.is_dir():
        raise HTTPException(400, f"repo path {repo} is not a directory")
    elif not (repo / ".git").exists():
        raise HTTPException(400, f"repo path {repo} is not a git repository")
    return repo, config_with_keys(ctx)


def config_with_keys(ctx: DashboardContext) -> FactoryConfig:
    """factory.yaml, with every API key it names set (env or secrets file). HTTP 400 otherwise."""
    try:
        config = load_config(ctx.config_path, check_env=False)
    except ConfigError as exc:
        raise HTTPException(400, f"{ctx.config_path}: " + "; ".join(exc.errors)) from exc
    secrets.load_file(ctx.secrets_path)  # a key saved or edited since startup counts
    missing = missing_env_vars(config)
    if missing:
        raise HTTPException(400, _missing_keys_message(missing))
    return config


def init_new_project(ctx: DashboardContext, repo: Path) -> None:
    """Create the folder, ``git init`` and one empty initial commit. Re-checks that
    the folder is missing or empty right before touching it."""
    if not _can_create(repo):
        raise HTTPException(400, f"repo path {repo} already has files in it; not creating a project")
    repo.mkdir(parents=True, exist_ok=True)
    env = scrubbed_env(ctx.home / "sandbox_home")
    try:
        run_git_checked(repo, ["init", "-q", "-b", "main"], env)
        run_git_checked(repo, ["-c", "user.name=factory", "-c", "user.email=factory@local",
                               "commit", "-q", "--allow-empty", "--no-verify", "-m", "Initial commit"], env)
    except (GitError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(500, f"could not create a git project at {repo}: {exc}") from exc


def run_argv(ctx: DashboardContext, ticket: Path, repo: Path | str, run_id_file: Path) -> list[str]:
    """``factory run`` with the dashboard's own config; no dashboard of its own."""
    return [
        sys.executable, "-m", "factory.cli", "run",
        "--ticket", str(ticket), "--repo", str(repo),
        "--config", str(ctx.config_path), "--no-dashboard",
        "--run-id-file", str(run_id_file),
    ]


def start_run(ctx: DashboardContext, ticket_text: str, repo_path: str,
              create_project: bool = False) -> Launch:
    repo, config = check_new_run(ctx, ticket_text, repo_path, create_project)
    if create_project and isinstance(repo, Path):
        init_new_project(ctx, repo)
    launch = _new_launch(ctx)
    ticket = launch.dir / "ticket.md"
    ticket.write_text(ticket_text if ticket_text.endswith("\n") else ticket_text + "\n", encoding="utf-8")
    return _spawn(ctx, launch, run_argv(ctx, ticket, repo, launch.run_id_file), config)


RESUMABLE_NOT = {"done": "is done", "partial": "ended partial; its merged work was handed over, start a new run",
                 "failed": "failed; a failed run cannot be resumed, start a new run"}


def resume_run(ctx: DashboardContext, run_id: str) -> Launch:
    """Start ``factory run --resume`` for a stopped or killed run (§23.14). 409 while a
    process still works on it or when it ended; 400 when a key is missing."""
    store = _store(ctx, run_id)
    if run_is_live(store):
        raise HTTPException(409, f"run {store.run_id} is already running")
    phase = store.load_state().phase
    if phase in RESUMABLE_NOT:
        raise HTTPException(409, f"run {store.run_id} {RESUMABLE_NOT[phase]}")
    config = config_with_keys(ctx)
    launch = _new_launch(ctx)
    argv = [sys.executable, "-m", "factory.cli", "run", "--resume", store.run_id,
            "--config", str(ctx.config_path), "--no-dashboard", "--run-id-file", str(launch.run_id_file)]
    return _spawn(ctx, launch, argv, config)


def rerun_run(ctx: DashboardContext, run_id: str) -> Launch:
    """Start a new run with a failed run's ticket and repo (§23.14: a failed run cannot be
    resumed). Goes through the same checks as New run; the failed run is left as it is."""
    store = _store(ctx, run_id)
    if run_is_live(store):
        raise HTTPException(409, f"run {store.run_id} is already running")
    phase = store.load_state().phase
    if phase != "failed":
        raise HTTPException(409, f"run {store.run_id} is {phase}; only a failed run can be run again")
    try:
        inputs = json.loads((Path(store.run_dir) / RUN_INPUTS_FILE).read_text(encoding="utf-8"))
        repo, ticket_path = str(inputs["repo_source"]), Path(str(inputs["ticket_path"]))
        if ticket_path.stat().st_size > MAX_TICKET_BYTES:
            raise HTTPException(400, f"the ticket is larger than {MAX_TICKET_BYTES} bytes")
        ticket_text = ticket_path.read_text(encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, f"run {store.run_id} has no saved ticket and repo to run again "
                                 f"({exc.__class__.__name__}); start a new run") from exc
    return start_run(ctx, ticket_text, repo)


def recheck_run(ctx: DashboardContext, run_id: str) -> Launch:
    """Start ``factory recheck`` for a run that ended failed or partial (§23.38)."""
    store = _store(ctx, run_id)
    if run_is_live(store):
        raise HTTPException(409, f"run {store.run_id} is already running")
    state = store.load_state()
    if state.phase not in ("failed", "partial"):
        raise HTTPException(409, f"run {store.run_id} is {state.phase}; only a failed or partial run can be re-checked")
    if not state.tasks or any(t.status not in ("merged", "failed", "skipped") for t in state.tasks):
        raise HTTPException(409, f"run {store.run_id} did not finish building; there is nothing to re-check")
    config = config_with_keys(ctx)
    launch = _new_launch(ctx)
    argv = [sys.executable, "-m", "factory.cli", "recheck", store.run_id,
            "--config", str(ctx.config_path), "--run-id-file", str(launch.run_id_file)]
    return _spawn(ctx, launch, argv, config)


def _new_launch(ctx: DashboardContext) -> Launch:
    launch_id = uuid.uuid4().hex[:12]
    launch = Launch(launch_id, ctx.home / "launches" / launch_id)
    launch.dir.mkdir(parents=True, exist_ok=False)
    return launch


def _spawn(ctx: DashboardContext, launch: Launch, argv: list[str], config: FactoryConfig) -> Launch:
    try:
        launch.process = ctx.launcher(argv, launch.log, ctx.cwd, secrets.child_env(config.required_env_vars()))
    except OSError as exc:
        raise HTTPException(500, f"could not start factory run: {exc}") from exc
    ctx.launches[launch.id] = launch
    return launch


def describe_launch(launch: Launch) -> dict[str, Any]:
    run_id = None
    if launch.run_id_file.is_file():
        text = launch.run_id_file.read_text(encoding="utf-8").strip()
        run_id = text if is_valid_run_id(text) else None
    code = launch.process.poll() if launch.process is not None else None
    if run_id:
        status = "started"
    elif code is None:
        status = "starting"
    else:
        status = "exited"
    log_tail = ""
    if status == "exited" and launch.log.is_file():
        log_tail = launch.log.read_text(encoding="utf-8", errors="replace")[-LOG_TAIL_CHARS:]
    return {"launch_id": launch.id, "status": status, "run_id": run_id,
            "returncode": code, "log_tail": log_tail}


# --- serving ------------------------------------------------------------------


def bind_socket(port: int) -> socket.socket:
    """The dashboard's socket on HOST:port, bound with SO_REUSEADDR as uvicorn binds
    its own: a port a stopped dashboard left in TIME_WAIT is free, and only a live
    listener makes it busy. Raises OSError (EADDRINUSE) if it is taken."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
    except OSError:
        sock.close()
        raise
    return sock


def dashboard_port() -> int:
    """``FACTORY_DASHBOARD_PORT`` if set, else 8765. Raises ValueError for a non-port value."""
    raw = os.environ.get(PORT_ENV, "").strip()
    if not raw:
        return DEFAULT_PORT
    if not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{PORT_ENV}={raw!r} is not a port number (1-65535)")
    return int(raw)


def port_free(port: int) -> bool:
    """True unless something is listening on HOST:port (same bind as the server)."""
    try:
        sock = bind_socket(port)
    except OSError:
        return False
    sock.close()
    return True


def make_server(ctx: DashboardContext):  # noqa: ANN201 - uvicorn.Server
    import uvicorn

    config = uvicorn.Config(create_app(ctx), host=HOST, port=ctx.port, log_level="warning")
    return uvicorn.Server(config)


def serve(ctx: DashboardContext) -> None:
    """Blocking: ``factory dashboard``. Serves on the ``bind_socket`` socket."""
    make_server(ctx).run(sockets=[bind_socket(ctx.port)])


def serve_in_background(ctx: DashboardContext):  # noqa: ANN201 - threading.Thread | None
    """For ``factory run``: start the dashboard on a daemon thread. Returns None if
    the port is taken (another dashboard is up); the run continues either way. The
    socket is bound here and handed to uvicorn, so check and bind cannot disagree."""
    try:
        sock = bind_socket(ctx.port)
    except OSError:
        return None
    server = make_server(ctx)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="factory-dashboard", daemon=True)
    thread.start()
    return thread


def context_for(config_path: Path, home: Path, default_run: str | None = None,
                port: int = DEFAULT_PORT, secrets_path: Path | None = None) -> DashboardContext:
    """Dashboard context; loads the secrets file so the Models page, Test pings and
    runs started from the page have the keys without loading them in the terminal."""
    secrets.load_file(secrets_path)
    return DashboardContext(home=home, config_path=Path(config_path).resolve(), cwd=Path(os.getcwd()),
                            default_run=default_run, port=port, secrets_path=secrets_path)
