"""`factory` command line (SPEC §19).

`doctor` (M1), `run`/`answer`/`stop` (M4), `status`/`dashboard`/`report` (M7),
`setup-repo` and `run --repo <github>` / `--issue` (§13, §23.46). `eval` is a stub.
"""

from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

from factory import secrets
from factory.config import ConfigError, load_config
from factory.llm.client import LLMClient
from factory.stations.preflight import Check, passed, run_doctor

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_CONFIG = 2
EXIT_STOPPED = 3

app = typer.Typer(
    name="factory",
    help="Software factory: ticket in, tested and committed code out.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()

ConfigOption = Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yaml.")]
DEFAULT_CONFIG = Path("factory.yaml")


def _not_implemented(command: str) -> NoReturn:
    console.print(f"[yellow]factory {command}: not implemented yet.[/yellow]")
    raise typer.Exit(EXIT_FAILURES)


def _load(config: Path):
    """Load factory.yaml, printing every error and exiting 2 on failure. Keys come
    from the environment or the secrets file (as the dashboard reads them, §23.14),
    so a terminal does not need `source secrets.env` first."""
    secrets.load_file()
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)
    from factory.sandbox.env import apply_project_env

    apply_project_env(cfg)  # the project's DATABASE_URL etc. for its tests and app (§23.47)
    return cfg


def _load_no_env(config: Path):
    """Config for commands that only read run files: secret env vars not required."""
    try:
        return load_config(config, check_env=False)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)


def _open_run(cfg, run_id: str):  # noqa: ANN001, ANN202 - FactoryConfig -> RunStore
    from factory.runstore import RunStore

    try:
        store = RunStore.open(cfg.home_path(), run_id)
        store.load_state()
    except (ValueError, OSError):
        console.print(f"[red]no run {escape(run_id)} under {escape(str(cfg.home_path()))}[/red]")
        raise typer.Exit(EXIT_FAILURES)
    return store


@app.command()
def doctor(
    repo: Annotated[Path | None, typer.Option(help="Target repo for the smoke check.")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Preflight checks (FR-1): config, models, binaries, repo smoke check.
    Exits 0 only when every check passes, else 2."""
    cfg = _load(config)  # reads the secrets file too, like run and dashboard (§23.35)
    console.print(f"[green]config OK[/green] ({escape(str(config))})")
    with LLMClient(cfg) as client:
        checks = run_doctor(cfg, client, repo)
    for check in checks:
        _print_check(check)
    if passed(checks):
        console.print("[green]doctor: all checks passed[/green]")
        raise typer.Exit(EXIT_OK)
    failed = sum(c.status == "fail" for c in checks)
    console.print(f"[red]doctor: {failed} check(s) failed[/red]")
    raise typer.Exit(EXIT_CONFIG)


_STATUS_STYLE = {"ok": "green", "warn": "yellow", "skip": "dim", "fail": "red"}


def _print_check(check: Check) -> None:
    style = _STATUS_STYLE[check.status]
    first, *rest = check.detail.splitlines() or [""]
    console.print(f"[{style}]{check.status.upper():4}[/{style}] {escape(check.name)}: {escape(first)}")
    for line in rest:
        console.print(f"       {escape(line)}", highlight=False)


@app.command("setup-repo")
def setup_repo(
    url: Annotated[str | None, typer.Argument(help="GitHub repo: owner/repo or its URL (default: github.upstream).")] = None,
    create: Annotated[bool, typer.Option("--create", help="Create the repo under your account first "
                                                           "(name or owner/name), with a first commit.")] = False,
    public: Annotated[bool, typer.Option("--public/--private", help="With --create: visibility.")] = False,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Fork (unless you own the repo or github.fork is false) and clone it into
    <home>/sources/. Prints the path to use as --repo (also in the dashboard)."""
    cfg = _load(config)
    target = url or cfg.github.upstream
    if not target:
        console.print("[red]setup-repo needs a repo (owner/repo or URL) or github.upstream in the config.[/red]")
        raise typer.Exit(EXIT_CONFIG)
    if create:
        target = _github_create(cfg, target, public)
    path = _github_setup(cfg, target)
    console.print(f"use: factory run --ticket <file> --repo {escape(str(path))}")


def _github_create(cfg, target: str, public: bool) -> str:  # noqa: ANN001 - FactoryConfig
    """Create a repo under the token's account (§23.49); returns owner/name."""
    from factory.vcs.github import GitHubAPI, GitHubError, find_token

    name = target.rstrip("/").split("/")[-1].removesuffix(".git")
    try:
        token, _where = find_token(cfg.github)
        with GitHubAPI(token) as api:
            ref = api.create_repo(name, private=not public, description="Built by a software factory")
    except GitHubError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_CONFIG) from None
    console.print(f"GitHub repo {escape(ref.full_name)} ({'public' if public else 'private'}) is ready")
    return ref.full_name


def _github_setup(cfg, target: str) -> Path:  # noqa: ANN001 - FactoryConfig
    """Fork + clone/refresh a GitHub repo into <home>/sources (§13, §23.46)."""
    from factory.sandbox.env import scrubbed_env
    from factory.vcs.github import GitHubAPI, GitHubError, find_token, parse_repo, setup_source

    try:
        ref = parse_repo(target)
        token, where = find_token(cfg.github)
        console.print(f"GitHub token: from {escape(where)}")
        env = scrubbed_env(cfg.home_path() / "sandbox" / "github")
        with GitHubAPI(token) as api:
            path, source = setup_source(ref, cfg.github, cfg.home_path(), env, api=api, token=token,
                                        log=lambda m: console.print(escape(m)))
    except GitHubError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_CONFIG) from None
    console.print(f"[green]{escape(source.upstream)}[/green] ready in {escape(str(path))} "
                  f"(base {escape(source.base_branch)}; run branches are pushed to {escape(source.push_repo)}"
                  f"{', a fork' if source.forked else ''})")
    return path


def _issue_ticket(cfg, issue: str, repo: str | None) -> tuple[Path, str]:  # noqa: ANN001
    """Write a GitHub issue as a ticket file; returns (file, the issue's repo)."""
    from factory.runstore import atomic_write_text
    from factory.vcs.github import GitHubAPI, GitHubError, find_token, parse_issue, parse_repo, ticket_from_issue

    try:
        ref, number = parse_issue(issue)
        if ref is None:
            ref = parse_repo(repo or cfg.github.upstream or "")
        token, _where = find_token(cfg.github)
        with GitHubAPI(token) as api:
            text = ticket_from_issue(api, ref, number)
    except GitHubError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_CONFIG) from None
    path = cfg.home_path() / "tickets" / f"{ref.owner}__{ref.name}-{number}.md"
    atomic_write_text(path, text)
    console.print(f"ticket from issue {escape(ref.full_name)}#{number}: {escape(str(path))}")
    return path, ref.full_name


def _repo_name_from(ticket: Path) -> str:
    """A GitHub repo name from the ticket's title: "Mini HRMS (Employee & Leave …)" -> mini-hrms."""
    import re

    from factory.stations.intake import ticket_title

    title = ticket_title(ticket.read_text(encoding="utf-8"), "factory-project")
    title = re.split(r"[(:\u2013\u2014-]", title)[0] or title
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-")
    return slug or "factory-project"


def _resolve_repo(cfg, repo: str | None) -> Path | None:  # noqa: ANN001
    """A local path as given; a GitHub repo (URL or owner/repo) is forked/cloned first."""
    from factory.vcs.github import is_github_source

    if repo is None and cfg.github.enabled:
        repo = cfg.github.upstream
    if repo is None:
        return None
    return _github_setup(cfg, repo) if is_github_source(repo) else Path(repo)


@app.command()
def run(
    ticket: Annotated[Path | None, typer.Option(help="Ticket markdown file.")] = None,
    repo: Annotated[str | None, typer.Option(
        help="Target repo: a local path, or a GitHub repo (owner/repo or URL) to fork, clone, push and PR.")] = None,
    issue: Annotated[str | None, typer.Option(
        help="Use a GitHub issue as the ticket: 80, #80 or its URL (instead of --ticket).")] = None,
    resume: Annotated[str | None, typer.Option(help="Continue the run with this id.")] = None,
    retry_failed: Annotated[bool, typer.Option("--retry-failed", help="With --resume: failed and skipped tasks get "
                                               "a fresh try on their saved branches; spec and plan are kept.")] = False,
    create_repo: Annotated[bool, typer.Option("--create-repo", help="New project on GitHub: create a repo under "
                                              "your account, named from the ticket title, and work in it.")] = False,
    public: Annotated[bool, typer.Option("--public/--private", help="With --create-repo: visibility.")] = False,
    watch_issues: Annotated[bool, typer.Option("--watch-issues", help="After the run, keep watching the GitHub "
                                               "repo's open issues: each new one is built as its own run.")] = False,
    watch_minutes: Annotated[int, typer.Option(help="With --watch-issues: stop watching after this long.")] = 480,
    no_dashboard: Annotated[bool, typer.Option("--no-dashboard")] = False,
    skip_doctor: Annotated[bool, typer.Option("--skip-doctor")] = False,
    run_id_file: Annotated[Path | None, typer.Option("--run-id-file", hidden=True,
                           help="Write the run id here once it exists (dashboard New run).")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Full run (--ticket FILE or --issue N, and --repo PATH|GITHUB), or --resume RUN_ID."""
    from factory.orchestrator import Orchestrator
    from factory.runstore import RunBusy

    cfg = _load(config)
    if not resume and issue is not None:
        if ticket is not None:
            console.print("[red]give --ticket or --issue, not both.[/red]")
            raise typer.Exit(EXIT_CONFIG)
        ticket, issue_repo = _issue_ticket(cfg, issue, repo)
        repo = repo or issue_repo
    if not resume and create_repo:
        if ticket is None:
            console.print("[red]--create-repo needs --ticket (the repo is named from its title).[/red]")
            raise typer.Exit(EXIT_CONFIG)
        repo = _github_create(cfg, repo or _repo_name_from(ticket), public)
    repo_path = None if resume else _resolve_repo(cfg, repo)
    with LLMClient(cfg) as client:
        if resume:
            try:
                orch = Orchestrator.resume(cfg, client, resume, skip_doctor=skip_doctor)
                if retry_failed:
                    retried = orch.retry_failed()
                    console.print(f"retrying: {', '.join(retried)} (spec and plan kept)" if retried
                                  else "nothing failed: resuming as it was")
            except RunBusy as exc:
                console.print(f"[red]{escape(str(exc))}; watch it on the dashboard or stop it first.[/red]")
                raise typer.Exit(EXIT_CONFIG) from None
            except FileNotFoundError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(EXIT_CONFIG) from None
        else:
            if ticket is None or repo_path is None:
                console.print("[red]run needs --ticket FILE (or --issue N) and --repo PATH|GITHUB "
                              "(or --resume RUN_ID).[/red]")
                raise typer.Exit(EXIT_CONFIG)
            orch = Orchestrator.start(cfg, client, ticket_path=ticket, repo_source=repo_path,
                                      skip_doctor=skip_doctor)
        console.print(f"run id: [bold]{orch.store.run_id}[/bold]")
        if run_id_file is not None:
            from factory.runstore import atomic_write_text

            atomic_write_text(run_id_file, orch.store.run_id + "\n")
        if not no_dashboard:
            _start_dashboard(config, cfg, orch.store.run_id)
        reporter = _status_reporter(orch, cfg)
        reporter.start()
        try:
            outcome = orch.run()
        finally:
            reporter.stop()  # one last report: the done/failed/stopped state
        if watch_issues and outcome != "stopped" and getattr(orch.inputs, "github", None) is not None:
            _watch_issues(cfg, client, orch, issue, watch_minutes)
    _report_run(orch, outcome)


def _watch_issues(cfg, client, first, ticket_issue: str | None, minutes: int) -> None:  # noqa: ANN001
    """New stories arrive as GitHub issues during the day (§23.49): poll the repo's open
    issues every minute; build each new one as its own run on the newest main, comment
    the result on the issue and close it when done. Handled issues are remembered in
    <home>/issues/<owner>__<repo>.json, so a restart never builds one twice. Ctrl+C stops."""
    import json as _json
    import time

    from factory.orchestrator import Orchestrator
    from factory.reporting.floor import FloorReporter
    from factory.runstore import atomic_write_text
    from factory.vcs.github import GitHubAPI, GitHubError, RepoRef, find_token, parse_issue, ticket_from_issue

    source = first.inputs.github
    ref = RepoRef.parse(source.upstream)
    state_file = cfg.home_path() / "issues" / f"{ref.owner}__{ref.name}.json"
    handled: set[int] = set(_json.loads(state_file.read_text())["handled"]) if state_file.is_file() else set()
    if ticket_issue:
        try:
            handled.add(parse_issue(ticket_issue)[1])
        except GitHubError:
            pass
    idle = FloorReporter(first.store, cfg.floor, repo_url=f"https://github.com/{source.push_repo}")
    deadline = time.monotonic() + minutes * 60
    last = first  # the latest run: its outcome is what the idle heartbeat reports
    console.print(f"watching {escape(ref.full_name)} for new issues (Ctrl+C to stop) …")
    try:
        while time.monotonic() < deadline:
            try:
                token, _where = find_token(cfg.github)
                with GitHubAPI(token) as api:
                    new = [i for i in api.open_issues(ref) if int(i["number"]) not in handled]
            except GitHubError as exc:
                console.print(f"[yellow]issue check failed: {escape(str(exc))}[/yellow]")
                new = []
            if not new:
                if cfg.floor.url:  # the last run's real outcome: done keeps the finish time, else blocked
                    delivered = last.state.phase in ("done", "partial")
                    beat = idle.heartbeat()
                    beat.update(status="done" if delivered else "blocked",
                                now=("Watching GitHub issues for new stories" if delivered else
                                     f"Last run ended {last.state.phase}; watching GitHub issues")[:200])
                    if delivered:
                        beat["stage"] = "ship"
                    idle.send(beat)
                time.sleep(60)
                continue
            number = int(new[0]["number"])
            handled.add(number)
            atomic_write_text(state_file, _json.dumps({"handled": sorted(handled)}) + "\n")
            path = cfg.home_path() / "tickets" / f"{ref.owner}__{ref.name}-{number}.md"
            with GitHubAPI(token) as api:
                atomic_write_text(path, ticket_from_issue(api, ref, number))
            console.print(f"[bold]new story: issue #{number} {escape(str(new[0].get('title', '')))}[/bold]")
            repo_path = _github_setup(cfg, ref.full_name)  # the newest main, with earlier runs' work
            orch = Orchestrator.start(cfg, client, ticket_path=path, repo_source=repo_path)
            console.print(f"run id: [bold]{orch.store.run_id}[/bold]")
            reporter = _status_reporter(orch, cfg)
            reporter.start()
            try:
                outcome = orch.run()
            finally:
                reporter.stop()
            last = orch
            idle = FloorReporter(orch.store, cfg.floor, repo_url=f"https://github.com/{source.push_repo}")
            merged = sum(t.status == "merged" for t in orch.state.tasks)
            body = (f"The software factory built this story in run `{orch.store.run_id}`: **{outcome}**, "
                    f"{merged}/{len(orch.state.tasks)} tasks merged and pushed to "
                    f"`{cfg.github.push_branch or orch.vcs.run_branch}`. Details: "
                    f"`factory-logs/{orch.store.run_id}/` and FACTORY.md.")
            try:
                with GitHubAPI(token) as api:
                    api.comment(ref, number, body)
                    if outcome in ("done", "partial"):
                        api.close_issue(ref, number)
            except GitHubError as exc:
                console.print(f"[yellow]could not update issue #{number}: {escape(str(exc))}[/yellow]")
    except KeyboardInterrupt:
        console.print("stopped watching issues.")


@app.command()
def recheck(
    run_id: Annotated[str, typer.Argument(help="A run that ended failed or partial.")],
    run_id_file: Annotated[Path | None, typer.Option("--run-id-file", hidden=True,
                           help="Write the run id here once the re-check holds the run (dashboard).")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Re-run only the final checks (final gate and QA) of a finished build, with a fresh
    budget; tasks stopped only by the budget get their remaining builder runs (§23.38)."""
    from factory.orchestrator import Orchestrator, RecheckRefused
    from factory.runstore import RunBusy

    cfg = _load(config)
    with LLMClient(cfg) as client:
        try:
            orch = Orchestrator.recheck(cfg, client, run_id)
        except (RecheckRefused, RunBusy, FileNotFoundError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(EXIT_CONFIG) from None
        console.print(f"re-checking run [bold]{orch.store.run_id}[/bold] (re-check {orch.state.rechecks})")
        if run_id_file is not None:
            from factory.runstore import atomic_write_text

            atomic_write_text(run_id_file, orch.store.run_id + "\n")
        reporter = _status_reporter(orch, cfg)
        reporter.start()
        try:
            outcome = orch.run()
        finally:
            reporter.stop()
    _report_run(orch, outcome)


def _status_reporter(orch, cfg):  # noqa: ANN001, ANN202 - Orchestrator, FactoryConfig -> StatusReporter
    from factory.reporting.status import StatusReporter

    def echo(text: str) -> None:
        console.print(text, markup=False, highlight=False)

    from factory.reporting.floor import FloorReporter, Reporters

    status = StatusReporter(orch.store, cfg.status.every_seconds, events=orch.events, echo=echo)
    if not cfg.floor.url:
        return status
    github = getattr(orch.inputs, "github", None)
    repo_url = f"https://github.com/{github.push_repo}" if github else None
    floor = FloorReporter(orch.store, cfg.floor, repo_url=repo_url, live=lambda: True)
    console.print(f"Factory Floor: reporting to {escape(cfg.floor.url)} "
                  f"({'token set' if secrets.is_set(cfg.floor.token_env or '') else 'TOKEN NOT SET'})")
    return Reporters(status, floor)


def _start_dashboard(config: Path, cfg, run_id: str) -> None:  # noqa: ANN001 - FactoryConfig
    from factory.dashboard.app import HOST, context_for, dashboard_port, serve_in_background

    try:
        port = dashboard_port()
    except ValueError as exc:  # the run goes on without its dashboard
        console.print(f"[yellow]dashboard not started: {escape(str(exc))}[/yellow]")
        return
    ctx = context_for(config, cfg.home_path(), default_run=run_id, port=port)
    if serve_in_background(ctx) is None:
        console.print(f"[yellow]dashboard: port {port} is busy; open the running one or "
                      f"`factory dashboard --run {run_id}` on another --port.[/yellow]")
    else:
        console.print(f"dashboard: http://{HOST}:{port}/?run={run_id}")


def _report_run(orch: "object", outcome: str) -> None:
    from factory.orchestrator import Orchestrator

    assert isinstance(orch, Orchestrator)
    store = orch.store
    console.print(f"summary: {escape(str(store.summary_md))}")
    if outcome == "stopped":
        console.print(f"resume with: factory run --resume {store.run_id}")
        console.print("[yellow]stopped by operator (resumable).[/yellow]")
        raise typer.Exit(EXIT_STOPPED)
    if outcome == "failed":
        console.print("[red]run failed.[/red]")
        raise typer.Exit(EXIT_FAILURES)
    if outcome == "partial":
        console.print("[yellow]partial: merged work handed over, but not every check passed.[/yellow]")
        raise typer.Exit(EXIT_FAILURES)
    failed = [t for t in orch.state.tasks if t.status in ("failed", "skipped")]
    if failed:
        console.print(f"[yellow]done with {len(failed)} failed/skipped task(s).[/yellow]")
        raise typer.Exit(EXIT_FAILURES)
    console.print("[green]done.[/green]")
    raise typer.Exit(EXIT_OK)


@app.command()
def floor(
    run_id: Annotated[str, typer.Argument(help="The run to report (it may already be running).")],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Report a run to Factory Floor from its own process (§23.49): the reporter only
    reads the run's files, so it can join a run that is already going. Stops when the
    run ends (sending done for a delivered run), or on Ctrl+C."""
    import time

    from factory.reporting.floor import FloorReporter
    from factory.runstore import run_is_live

    cfg = _load_no_env(config)
    secrets.load_file()
    if not cfg.floor.url or not secrets.is_set(cfg.floor.token_env or ""):
        console.print("[red]set floor.url in the config and the token in secrets.env first[/red]")
        raise typer.Exit(EXIT_CONFIG)
    store = _open_run(cfg, run_id)
    source = None
    try:
        import json as _json

        source = (_json.loads((store.run_dir / "inputs.json").read_text()).get("github") or {}).get("push_repo")
    except (OSError, ValueError):
        pass
    reporter = FloorReporter(store, cfg.floor, repo_url=f"https://github.com/{source}" if source else None)
    reporter.start()
    console.print(f"reporting run {escape(run_id)} to {escape(cfg.floor.url)} (Ctrl+C to stop)")
    try:
        while store.load_state().phase not in ("done", "partial", "failed") or run_is_live(store):
            time.sleep(15)
    except KeyboardInterrupt:
        pass
    finally:
        reporter.stop()


@app.command()
def answer(
    run_id: Annotated[str, typer.Argument()],
    qid: Annotated[str, typer.Argument()],
    text: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Answer an open question."""
    from factory.questions import QuestionError, answer_open_question

    cfg = _load_no_env(config)
    store = _open_run(cfg, run_id)
    try:
        recorded = answer_open_question(store, qid, text)
    except QuestionError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_FAILURES)
    console.print(f"[green]recorded answer to {escape(qid)}: {escape(recorded)}[/green]")


@app.command()
def stop(
    run_id: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Graceful stop: the orchestrator finishes the current job and stops."""
    cfg = _load_no_env(config)
    store = _open_run(cfg, run_id)
    Path(store.stop_file).write_text("stop\n", encoding="utf-8")
    console.print(f"[yellow]STOP written for {escape(run_id)}; it will stop after the current job.[/yellow]")


@app.command()
def dashboard(
    run_id: Annotated[str | None, typer.Option("--run", help="Run id (default: the newest run).")] = None,
    port: Annotated[int | None, typer.Option(help="Default: FACTORY_DASHBOARD_PORT, else 8765.")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Control screen (binds to 127.0.0.1). Shows runs and starts new ones."""
    from factory.dashboard.app import HOST, context_for, dashboard_port, port_free, serve

    if port is None:
        try:
            port = dashboard_port()
        except ValueError as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(EXIT_FAILURES)
    cfg = _load_no_env(config)
    if run_id is not None:
        _open_run(cfg, run_id)
    from factory.sandbox.env import apply_project_env

    secrets.load_file()
    apply_project_env(cfg)  # "Run app" on the Result page needs the project's DATABASE_URL etc.
    if not port_free(port):
        console.print(f"[red]port {port} on {HOST} is busy (another dashboard?). Use --port.[/red]")
        raise typer.Exit(EXIT_FAILURES)
    suffix = f"/?run={run_id}" if run_id else "/"
    console.print(f"dashboard: http://{HOST}:{port}{suffix}  (Ctrl+C to quit)")
    serve(context_for(config, cfg.home_path(), default_run=run_id, port=port))


@app.command("eval")
def eval_command(
    config: ConfigOption = DEFAULT_CONFIG,
    only: Annotated[str | None, typer.Option(help="Run only this ticket id.")] = None,
    label: Annotated[str | None, typer.Option(help="Label for the scoreboard.")] = None,
) -> None:
    """Practice evaluation on practice/tickets."""
    _not_implemented("eval")


@app.command()
def status(
    run_id: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Print the latest status report."""
    from factory.reporting.status import render_status

    cfg = _load_no_env(config)
    store = _open_run(cfg, run_id)
    path = Path(store.status_md)
    if path.exists():
        console.print(path.read_text(encoding="utf-8"), end="", markup=False, highlight=False)
    else:
        console.print(render_status(store.load_state()), markup=False, highlight=False)


@app.command()
def report(
    run_id: Annotated[str, typer.Argument()],
    compare: Annotated[list[str] | None, typer.Option("--compare", help="Another run id to compare (repeatable).")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Run report (timeline, tokens, loops, totals); also writes runs/<id>/report.json."""
    from factory.reporting.report import compare_runs, render_text, write_report

    cfg = _load_no_env(config)
    store = _open_run(cfg, run_id)
    result = write_report(store)
    rows = compare_runs(cfg.home_path(), [run_id, *[c for c in compare or [] if c != run_id]]) if compare else None
    console.print(render_text(result, rows), end="", markup=False, highlight=False, soft_wrap=True)
    console.print(f"written: {escape(str(store.report_json))}", highlight=False)


if __name__ == "__main__":
    app()
