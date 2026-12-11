"""`factory` command line (SPEC §19).

`doctor` (M1), `run`/`answer`/`stop` (M4), `status`/`dashboard`/`report` (M7).
`setup-repo` and `eval` are stubs until their milestones.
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
        return load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)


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
def setup_repo(url: Annotated[str, typer.Argument(help="GitHub repo URL.")]) -> None:
    """Fork (if configured) and clone into <home>/sources/."""
    _not_implemented("setup-repo")


@app.command()
def run(
    ticket: Annotated[Path | None, typer.Option(help="Ticket markdown file.")] = None,
    repo: Annotated[Path | None, typer.Option(help="Local path of the target repo.")] = None,
    resume: Annotated[str | None, typer.Option(help="Continue the run with this id.")] = None,
    no_dashboard: Annotated[bool, typer.Option("--no-dashboard")] = False,
    skip_doctor: Annotated[bool, typer.Option("--skip-doctor")] = False,
    run_id_file: Annotated[Path | None, typer.Option("--run-id-file", hidden=True,
                           help="Write the run id here once it exists (dashboard New run).")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Full run (--ticket FILE --repo PATH), or --resume RUN_ID."""
    from factory.orchestrator import Orchestrator
    from factory.runstore import RunBusy

    cfg = _load(config)
    with LLMClient(cfg) as client:
        if resume:
            try:
                orch = Orchestrator.resume(cfg, client, resume, skip_doctor=skip_doctor)
            except RunBusy as exc:
                console.print(f"[red]{escape(str(exc))}; watch it on the dashboard or stop it first.[/red]")
                raise typer.Exit(EXIT_CONFIG) from None
            except FileNotFoundError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(EXIT_CONFIG) from None
        else:
            if ticket is None or repo is None:
                console.print("[red]run needs --ticket FILE and --repo PATH (or --resume RUN_ID).[/red]")
                raise typer.Exit(EXIT_CONFIG)
            orch = Orchestrator.start(cfg, client, ticket_path=ticket, repo_source=repo, skip_doctor=skip_doctor)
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
    _report_run(orch, outcome)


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

    return StatusReporter(orch.store, cfg.status.every_seconds, events=orch.events, echo=echo)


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
