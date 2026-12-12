"""Baseline station (SPEC §5.1 station 2b, FR-1/FR-8).

Code only. Runs the install step (§10.5) on the factory clone, then records
``baseline.json`` (build/lint/test results before any change) with the reusable
``gates/runner.record_baseline``, and fills the ``## Baseline`` section of
``repo_map.md``. A failed install does not stop the run: the baseline records
what works and the ratchet (§11.2) allows a red baseline.
"""

import re
from collections.abc import Callable, Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.runner import RunEnv, record_baseline
from factory.install import install_dependencies, link_dependency_dirs
from factory.models import Baseline, Commands
from factory.runstore import RunStore, atomic_write_json


def _baseline_line(baseline: Baseline) -> str:
    if baseline.test_parsed:
        passing = len(baseline.passing_tests)
        total = len(baseline.all_tests)
        return f"tests passing before any change: {passing} of {total}"
    if baseline.test_failure_count is not None:
        return f"tests before any change: {baseline.test_failure_count} failing (generic runner)"
    return "tests before any change: unknown (generic runner, no parsable results)"


def fill_baseline_section(repo_map_md: Path, baseline: Baseline) -> None:
    """Replace the body under ``## Baseline`` with the baseline line (keep headings)."""
    text = repo_map_md.read_text(encoding="utf-8")
    line = _baseline_line(baseline)
    pattern = re.compile(r"(^## Baseline[^\n]*\n)(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
    if pattern.search(text):
        new = pattern.sub(lambda m: f"{m.group(1)}{line}\n", text)
    else:  # no Baseline heading (should not happen: the model schema requires it)
        new = text.rstrip() + f"\n\n## Baseline\n{line}\n"
    repo_map_md.write_text(new, encoding="utf-8")


def run_baseline(
    store: RunStore,
    config: FactoryConfig,
    *,
    repo: Path,
    commands: Commands,
    install_env: Mapping[str, str],
    test_env: Callable[[], Mapping[str, str]],
    events: EventWriter | None = None,
) -> Baseline:
    """Install, record baseline.json, fill repo_map Baseline. Returns the Baseline.
    ``test_env`` is called after the install: the env puts the new ``.venv`` on PATH."""
    limits = config.limits
    if commands.install:
        result = install_dependencies(
            repo, list(commands.install), install_env,
            limits.command_timeout_seconds, limits.tool_output_max_lines,
        )
        if events is not None:
            events.emit("dependency", station="baseline", detail=result.event_detail())

    renv = RunEnv(repo, test_env(), limits.command_timeout_seconds, limits.tool_output_max_lines)
    baseline = record_baseline(commands, renv)
    atomic_write_json(Path(store.baseline_json), baseline)
    if Path(store.repo_map_md).exists():
        fill_baseline_section(Path(store.repo_map_md), baseline)
    return baseline


def link_worktree_deps(repo: Path, worktree: Path) -> list[str]:
    """Symlink the clone's installed ``node_modules``/``.venv`` into a new worktree (§10.5)."""
    return link_dependency_dirs(repo, worktree)
