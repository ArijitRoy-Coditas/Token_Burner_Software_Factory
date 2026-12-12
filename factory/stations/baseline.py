"""Baseline station (SPEC §5.1 station 2b, FR-1/FR-8).

Code only. Runs the install step (§10.5) on the factory clone, then records
``baseline.json`` (build/lint/test results before any change) with the reusable
``gates/runner.record_baseline``, and fills the ``## Baseline`` section of
``repo_map.md``. A failed install does not stop the run: the baseline records
what works and the ratchet (§11.2) allows a red baseline.
"""

import re
from collections.abc import Mapping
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
    test_env: Mapping[str, str],
    events: EventWriter | None = None,
) -> Baseline:
    """Install, record baseline.json, fill repo_map Baseline. Returns the Baseline."""
    limits = config.limits
    if commands.install:
        result = install_dependencies(
            repo, list(commands.install), install_env,
            limits.command_timeout_seconds, limits.tool_output_max_lines,
        )
        if events is not None:
            events.emit("dependency", station="baseline", detail=result.event_detail())

    renv = RunEnv(repo, test_env, limits.command_timeout_seconds, limits.tool_output_max_lines)
    baseline = record_baseline(commands, renv)
    atomic_write_json(Path(store.baseline_json), baseline)
    if Path(store.repo_map_md).exists():
        fill_baseline_section(Path(store.repo_map_md), baseline)
        add_package_rules(Path(store.repo_map_md), repo)
    return baseline


def link_worktree_deps(repo: Path, worktree: Path) -> list[str]:
    """Symlink the clone's installed ``node_modules``/``.venv`` into a new worktree (§10.5)."""
    return link_dependency_dirs(repo, worktree)


# --- agent rules shipped inside installed packages (§23.49) ------------------------
# A UI kit or SDK may ship rules for coding agents in its package (agents/llms.txt,
# AGENTS.md). They only exist after the install, so code adds them to repo_map.md,
# which Builders and the Reviewer read; agents cannot read node_modules themselves.

PACKAGE_RULE_GLOBS = ("node_modules/*/agents/llms.txt", "node_modules/@*/*/agents/llms.txt",
                      "node_modules/*/AGENTS.md", "node_modules/@*/*/AGENTS.md",
                      "*/node_modules/@*/*/agents/llms.txt", "*/*/node_modules/@*/*/agents/llms.txt",
                      "*/node_modules/*/agents/llms.txt", "*/*/node_modules/*/agents/llms.txt")
PACKAGE_RULES_HEADING = "## Package rules for agents"
PACKAGE_RULES_MAX_CHARS = 12000


def find_package_rules(repo: Path) -> dict[str, Path]:
    """Package name -> its agent rules file (first found), only for packages the repo
    declares itself (a direct dependency in some package.json), never transitive ones."""
    import json

    declared: set[str] = set()
    for manifest in [repo / "package.json", *repo.glob("*/package.json"), *repo.glob("*/*/package.json")]:
        if "node_modules" in manifest.parts:
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            if isinstance(data.get(section), dict):
                declared.update(data[section])
    found: dict[str, Path] = {}
    for pattern in PACKAGE_RULE_GLOBS:
        for path in sorted(repo.glob(pattern)):
            parts = path.relative_to(repo).parts
            i = len(parts) - 1 - parts[::-1].index("node_modules")
            name = "/".join(parts[i + 1:i + 3]) if parts[i + 1].startswith("@") else parts[i + 1]
            if name in declared and name not in found and path.is_file():
                found[name] = path
    return found


def add_package_rules(repo_map_md: Path, repo: Path) -> None:
    """Append (or replace) the Package rules section of repo_map.md. Never fails the run."""
    try:
        found = find_package_rules(repo)
        if not found:
            return
        budget = PACKAGE_RULES_MAX_CHARS
        chunks = [PACKAGE_RULES_HEADING,
                  "Rules the packages below ship for coding agents. Follow them for any code that uses "
                  "the package (for UI kits: use its components as documented, do not restyle them)."]
        for name, path in found.items():
            text = path.read_text(encoding="utf-8", errors="replace")[:max(budget, 0)]
            budget -= len(text)
            full = path.with_name("llms-full.txt")
            more = " (a longer version, llms-full.txt, ships with it)" if full.is_file() else ""
            chunks.append(f"### {name}{more}\n{text.strip()}")
            if budget <= 0:
                break
        text = repo_map_md.read_text(encoding="utf-8")
        head = text.split("\n" + PACKAGE_RULES_HEADING + "\n")[0]
        repo_map_md.write_text(head.rstrip() + "\n\n" + "\n\n".join(chunks) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 - extra context only
        return

