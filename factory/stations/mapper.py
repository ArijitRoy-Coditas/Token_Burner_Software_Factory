"""Mapper station (SPEC §5.1 station 2, FR-2).

Code detects the runner, build and install commands (§6.2 table, never the
agent). The Mapper agent (read-only on ``repo/``) fills the remaining command
fields and writes ``repo_map.md``. Code then forces ``test``/``test_single`` from
the runner adapter (§11.6), validates the commands for dangerous strings (§10.2),
and writes ``repo_map.md`` and ``commands.json``. The Baseline section of
``repo_map.md`` and the active standards packs are filled later (baseline station,
M12).

An **empty project** (no tracked files except a README and/or ``.gitignore``)
skips the model entirely: code writes a deterministic repo map saying so
(``empty_repo_map``) and the detected commands. There is nothing to map, and a
model asked to map nothing only lists the same empty tree again and again.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path

from factory.config import FactoryConfig
from factory.engines.base import AgentResult
from factory.gates.integrity import run_git_checked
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


# Files an "empty project" may already have (case-insensitive README.*, .gitignore).
_EMPTY_ALLOWED_RE = re.compile(r"^(readme(\.[A-Za-z0-9]+)?|\.gitignore)$", re.IGNORECASE)


def tracked_files(repo: Path, env: Mapping[str, str]) -> list[str]:
    out = run_git_checked(repo, ["ls-files", "-z"], env).stdout
    return [f for f in out.split("\0") if f]


def tracked_summary(files: list[str]) -> str:
    """Bounded and JSON-escaped inventory; disclose when it is only a sample."""
    listed = files[:60]
    return json.dumps({"total": len(files), "files": [p[:240] for p in listed],
                       "sample_only": len(files) > len(listed) or any(len(p) > 240 for p in listed)}) \
        .replace("<", r"\u003c").replace(">", r"\u003e")


def is_empty_project(files: list[str]) -> bool:
    """True when the only tracked files are a README and/or a .gitignore at the root."""
    return all(_EMPTY_ALLOWED_RE.match(f) for f in files)


def empty_repo_map(files: list[str], commands: Commands) -> str:
    """The deterministic repo map of an empty project (§6.2 headings, in order)."""
    present = ", ".join(sorted(files)) if files else "nothing (only the initial commit)"
    readme = next((f for f in sorted(files) if f.lower().startswith("readme")), None)
    return "\n".join([
        "# Repo map",
        "",
        "## Stack",
        "Empty project: no source code yet. The stack is whatever the ticket asks for.",
        "",
        "## Layout",
        f"Tracked files: {present}. No directories yet.",
        "",
        "## Commands",
        f"None detected (runner: {commands.runner}). Build and test commands come with the first code.",
        "",
        "## Conventions",
        "None yet (empty project). Follow the ticket and common conventions of the chosen stack.",
        "",
        "## Rules",
        "none found",
        "",
        "## Key files",
        readme or "none yet",
        "",
        "## Test auth",
        "none found",
        "",
        "## Baseline",
        "(filled by the baseline station)",
        "",
    ])


def _skip_outcome(output: MapperOutput) -> AgentOutcome:
    """An AgentOutcome for a station that did not need the model (no tokens, no steps)."""
    return AgentOutcome(result=AgentResult("done", output, Path(), 0, 0, 0, 0.0, 0.0, None), output=output)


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
    # Setup already runs before baseline. Repeating it as a build may try to
    # recreate a linked dependency directory in a later gate worktree.
    proposed_build = mc.build
    if proposed_build:
        stages = [stage.strip() for stage in proposed_build.split("&&")]
        if all(stage in detected.install for stage in stages):
            proposed_build = None
    commands = Commands(
        runner=detected.runner,
        install=list(detected.install),
        setup=None if mc.setup in detected.install else mc.setup,
        build=proposed_build or detected.build,
        lint=mc.lint,
        typecheck=mc.typecheck,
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
    dangerous commands.json. Returns the agent outcome (None output = agent failed).
    An empty project skips the agent (see module docstring)."""
    files = tracked_files(repo, env)
    if is_empty_project(files):
        return _write_empty_project(store, repo, files, events)
    outcome = run_role(
        client=client, store=store, config=config, role="mapper",
        model=config.model_for_role("mapper"), output_model=MapperOutput,
        template_vars={"detections": _detections_blob(repo), "rules_files": _rules_blob(repo),
                       "tracked_summary": tracked_summary(files)},
        workdir=repo, write_base=None, env=env, transcript_ident="mapper",
        max_steps=config.limits.agent_max_steps, events=events,
        max_files_read=config.limits.mapper_max_files_read,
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


def _write_empty_project(store: RunStore, repo: Path, files: list[str], events: EventSink | None) -> AgentOutcome:
    detected = detect(repo)
    commands = write_test_commands(Commands(runner=detected.runner, install=list(detected.install),
                                            build=detected.build, new_project=True))
    errors = validate_commands(commands)
    if errors:
        raise MapperError("; ".join(errors))
    output = MapperOutput(repo_map_md=empty_repo_map(files, commands), notes="empty project")
    atomic_write_text(Path(store.repo_map_md), output.repo_map_md)
    atomic_write_json(Path(store.commands_json), commands)
    if events is not None:
        events.emit("decision", station="mapper", detail={
            "decision": "empty project: repo map written by code, Mapper model skipped", "files": files})
    from factory.reporting.summary import append_decision

    append_decision(store, "mapper", "wrote the empty-project repo map without calling the model",
                    f"the repo tracks no files except {', '.join(files) or 'nothing'}")
    return _skip_outcome(output)
