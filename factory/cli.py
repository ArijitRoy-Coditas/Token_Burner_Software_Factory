"""`factory` command line (SPEC §19).

`doctor` runs the FR-1 preflight checks (M1); the other commands are stubs
until their milestones.
"""

from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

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
    """Load factory.yaml, printing every error and exiting 2 on failure."""
    try:
        return load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)


@app.command()
def doctor(
    repo: Annotated[Path | None, typer.Option(help="Target repo for the smoke check.")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Preflight checks (FR-1): config, models, binaries, repo smoke check.
    Exits 0 only when every check passes, else 2."""
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)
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
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Full run (--ticket FILE --repo PATH), or --resume RUN_ID."""
    from factory.orchestrator import Orchestrator

    cfg = _load(config)
    with LLMClient(cfg) as client:
        if resume:
            orch = Orchestrator.resume(cfg, client, resume, skip_doctor=skip_doctor)
        else:
            if ticket is None or repo is None:
                console.print("[red]run needs --ticket FILE and --repo PATH (or --resume RUN_ID).[/red]")
                raise typer.Exit(EXIT_CONFIG)
            orch = Orchestrator.start(cfg, client, ticket_path=ticket, repo_source=repo, skip_doctor=skip_doctor)
        console.print(f"run id: [bold]{orch.store.run_id}[/bold]")
        outcome = orch.run()
    _report_run(orch, outcome)


def _report_run(orch: "object", outcome: str) -> None:
    from factory.orchestrator import Orchestrator

    assert isinstance(orch, Orchestrator)
    store = orch.store
    console.print(f"summary: {escape(str(store.summary_md))}")
    console.print(f"resume with: factory run --resume {store.run_id}")
    if outcome == "stopped":
        console.print("[yellow]stopped by operator (resumable).[/yellow]")
        raise typer.Exit(EXIT_STOPPED)
    if outcome == "failed":
        console.print("[red]run failed.[/red]")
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
    from factory.questions import record_operator_answer
    from factory.runstore import RunStore

    cfg = _load(config)
    store = RunStore.open(cfg.home_path(), run_id)
    record_operator_answer(store, qid, text)
    console.print(f"[green]recorded answer to {escape(qid)}[/green]")


@app.command()
def stop(
    run_id: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Graceful stop: the orchestrator finishes the current job and stops."""
    from factory.runstore import RunStore

    cfg = _load(config)
    store = RunStore.open(cfg.home_path(), run_id)
    Path(store.stop_file).write_text("stop\n", encoding="utf-8")
    console.print(f"[yellow]STOP written for {escape(run_id)}; it will stop after the current job.[/yellow]")


@app.command()
def dashboard(
    run_id: Annotated[str, typer.Option("--run", help="Run id.")],
    port: Annotated[int, typer.Option()] = 8765,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Control screen (binds to 127.0.0.1)."""
    _not_implemented("dashboard")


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
    _not_implemented("status")


if __name__ == "__main__":
    app()
