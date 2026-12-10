"""`factory` command line (SPEC §19).

M0: every command is a stub, except that `doctor` already validates factory.yaml
(AC-1.1). Model pings, binaries and the repo smoke check come in M1; until then
doctor exits 2 even with a valid config, so scripts never read a pass.
"""

from pathlib import Path
from typing import Annotated, NoReturn

import typer
from rich.console import Console
from rich.markup import escape

from factory.config import ConfigError, load_config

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


@app.command()
def doctor(
    repo: Annotated[Path | None, typer.Option(help="Target repo for the smoke check.")] = None,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Preflight checks (FR-1): config, models, binaries, repo smoke check."""
    try:
        load_config(config)
    except ConfigError as exc:
        console.print(f"[red]{escape(str(config))}: {len(exc.errors)} problem(s)[/red]")
        for error in exc.errors:
            console.print(f"  - {escape(error)}")
        raise typer.Exit(EXIT_CONFIG)
    console.print(f"[green]config OK[/green] ({escape(str(config))})")
    console.print(
        "[red]doctor: checks not implemented yet (model pings, binaries, repo smoke check); "
        "preflight has NOT passed.[/red]"
    )
    raise typer.Exit(EXIT_CONFIG)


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
    _not_implemented("run")


@app.command()
def answer(
    run_id: Annotated[str, typer.Argument()],
    qid: Annotated[str, typer.Argument()],
    text: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Answer an open question."""
    _not_implemented("answer")


@app.command()
def stop(
    run_id: Annotated[str, typer.Argument()],
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Graceful stop."""
    _not_implemented("stop")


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
