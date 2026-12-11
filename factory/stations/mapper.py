"""Mapper station (SPEC §5.1 station 2, FR-2).

Code detects the runner, build and install commands (§6.2 table, never the
agent). The Mapper agent (read-only on ``repo/``) fills the remaining command
fields and writes ``repo_map.md``. Code then forces ``test``/``test_single`` from
the runner adapter (§11.6), validates the commands for dangerous strings (§10.2),
and writes ``repo_map.md`` and ``commands.json``. The Baseline section of
``repo_map.md`` and the active standards packs are filled later (baseline station,
M12).
"""

import json
from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.gates.runner import detect, write_test_commands
from factory.llm.client import LLMClient
from factory.models import Commands, MapperOutput
from factory.runstore import RunStore, atomic_write_json, atomic_write_text
from factory.sandbox.commands import validate_commands
from factory.stations.agents import AgentOutcome, run_role
from factory.tools.context import EventSink

# Repo rules files surfaced to the Mapper (truncated); standards packs come later.
RULES_FILES = (
    "AGENTS.md", "CLAUDE.md", ".cursorrules", ".cursor/rules", "CONTRIBUTING.md",
    "CONVENTIONS.md", ".windsurfrules", "GEMINI.md",
)
RULES_MAX_CHARS = 8000  # ~2,000 tokens per the §8.3 truncation rule, across all files


class MapperError(Exception):
    """commands.json produced by the Mapper is dangerous (§10.2)."""


def _detections_blob(repo: Path) -> str:
    detected = detect(repo)
    return json.dumps({
        "runner": detected.runner,
        "build": detected.build,
        "install": list(detected.install),
        "test": detected.commands.test,
        "test_single": detected.commands.test_single,
    }, indent=2)


def _rules_blob(repo: Path) -> str:
    chunks: list[str] = []
    budget = RULES_MAX_CHARS
    for name in RULES_FILES:
        path = repo / name
        if not path.is_file() or budget <= 0:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")[:budget]
        budget -= len(text)
        chunks.append(f"--- {name} ---\n{text}")
    return "\n\n".join(chunks) if chunks else "none found"


def _merge_commands(repo: Path, out: MapperOutput) -> Commands:
    detected = detect(repo)
    mc = out.commands
    commands = Commands(
        runner=detected.runner,
        install=list(detected.install),
        build=mc.build or detected.build,
        lint=mc.lint,
        start=mc.start,
        start_url=mc.start_url,
        start_ready_regex=mc.start_ready_regex,
        ui_auth=mc.ui_auth,
    )
    if commands.runner == "generic":
        commands = commands.model_copy(update={"test": mc.test, "test_single": mc.test_single})
    return write_test_commands(commands)


def run_mapper(
    client: LLMClient,
    store: RunStore,
    config: FactoryConfig,
    *,
    repo: Path,
    env: Mapping[str, str],
    events: EventSink | None = None,
) -> AgentOutcome:
    """Run the Mapper agent and write repo_map.md + commands.json. Raises on a
    dangerous commands.json. Returns the agent outcome (None output = agent failed)."""
    outcome = run_role(
        client=client, store=store, config=config, role="mapper",
        model=config.model_for_role("mapper"), output_model=MapperOutput,
        template_vars={"detections": _detections_blob(repo), "rules_files": _rules_blob(repo)},
        workdir=repo, write_base=None, env=env, transcript_ident="mapper",
        max_steps=config.limits.agent_max_steps, events=events,
    )
    if outcome.output is None:
        return outcome
    out: MapperOutput = outcome.output  # type: ignore[assignment]
    commands = _merge_commands(repo, out)
    errors = validate_commands(commands)
    if errors:
        raise MapperError("; ".join(errors))
    atomic_write_text(Path(store.repo_map_md), out.repo_map_md.rstrip() + "\n")
    atomic_write_json(Path(store.commands_json), commands)
    return outcome
