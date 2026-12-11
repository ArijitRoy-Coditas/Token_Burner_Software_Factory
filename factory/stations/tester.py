"""Tester station (SPEC §5.1 station 4, §6.4, FR-4).

Before any task is planned or built, the Tester writes hidden acceptance tests
from the spec and acceptance criteria (both derived from the ticket) and the
repo at the **base commit**:

- it reads ``wt/_tester``, a detached worktree pinned at the base commit, so it
  never sees Builder work;
- its ``write_file`` resolves against ``runs/<id>/hidden_tests/files/``, outside
  every worktree, so no Builder can read the tests (§10.1 path policy);
- code validates the output (every file written, a test file, every api/logic
  criterion covered, Python files compile) with the station repair loop;
- the red check runs the tests at the base commit in a throwaway ``red/``
  worktree and lists tests that already pass (``unexpected_passes``).

Runs synchronously after the Analyst (SPEC §5.1 runs it concurrently; §23.21).
"""

import ast
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.hidden import AC_IN_NAME, copy_hidden, run_file, target_problem, uncovered
from factory.gates.integrity import is_test_file, run_git
from factory.gates.runner import RunEnv
from factory.llm.client import LLMClient
from factory.models import (
    Acceptance,
    Commands,
    HiddenTestFile,
    HiddenTestManifest,
    RedCheck,
    TesterOutput,
    UiChecks,
)
from factory.runstore import RunStore, atomic_write_json
from factory.stations.agents import AgentOutcome, run_role
from factory.stations.baseline import link_worktree_deps


@dataclass
class TesterResult:
    outcome: AgentOutcome
    manifest: HiddenTestManifest | None


def validate_tester_output(output: TesterOutput, acceptance: Acceptance, files_root: Path,
                           runner: str, base_worktree: Path | None = None) -> list[str]:
    """Code checks on the Tester's output (repair messages; empty = ok). With
    ``base_worktree``, a destination that exists at base or runs through a
    symlink is refused (the gate would refuse it too, §23.22)."""
    errors: list[str] = []
    known = {c.id for c in acceptance.criteria}
    for f in output.files:
        stored = files_root / f.target_path
        if not stored.is_file():
            errors.append(f"{f.target_path}: listed in files but never written with write_file")
            continue
        if not is_test_file(f.target_path, runner):  # type: ignore[arg-type]
            errors.append(f"{f.target_path}: not a test file name the {runner} runner collects")
        unknown = [ac for ac in f.covers if ac not in known]
        if unknown:
            errors.append(f"{f.target_path}: covers unknown criteria {', '.join(unknown)}")
        if base_worktree is not None and (problem := target_problem(base_worktree, f.target_path)):
            errors.append(problem)
        text = stored.read_text(encoding="utf-8", errors="replace")
        if f.target_path.endswith(".py"):
            try:
                ast.parse(text, filename=f.target_path)
            except SyntaxError as exc:
                errors.append(f"{f.target_path}: does not compile (line {exc.lineno}: {exc.msg})")
        if len(f.covers) > 1:
            named = {f"AC-{n}" for n in AC_IN_NAME.findall(text)}
            unnamed = [ac for ac in f.covers if ac not in named]
            if unnamed:
                errors.append(f"{f.target_path}: covers several criteria, so each test name must carry its AC id "
                              f"(e.g. test_ac1_..., 'AC-1: ...'); none names {', '.join(unnamed)}")
    missing = uncovered(acceptance, _manifest_files(output))
    if missing:
        errors.append("write at least one hidden test for each api/logic criterion; not covered: "
                      + ", ".join(missing))
    return errors


def _manifest_files(output: TesterOutput) -> list[HiddenTestFile]:
    return [HiddenTestFile(target_path=f.target_path, stored_as=f"files/{f.target_path}", covers=f.covers)
            for f in output.files]


def run_tester(client: LLMClient, store: RunStore, config: FactoryConfig, *, repo: Path, base: str,
               spec_text: str, acceptance: Acceptance, acceptance_text: str, repo_map_text: str,
               commands: Commands, env: Mapping[str, str], test_env_for: Callable[[Path], Mapping[str, str]],
               events: EventWriter | None = None) -> TesterResult:
    """Run the Tester at ``base``, validate, red-check and write the manifest."""
    files_root = store.hidden_files_dir
    files_root.mkdir(parents=True, exist_ok=True)
    worktree = store.tester_worktree
    add_detached_worktree(repo, worktree, base, env)
    try:
        outcome = run_role(
            client=client, store=store, config=config, role="tester",
            model=config.model_for_role("tester"), output_model=TesterOutput,
            template_vars={"spec": spec_text, "acceptance": acceptance_text, "repo_map": repo_map_text},
            workdir=worktree, write_base=files_root, env=env, transcript_ident="tester",
            max_steps=config.limits.agent_max_steps, events=events,
            extra_validate=lambda out: validate_tester_output(  # type: ignore[arg-type]
                out, acceptance, files_root, commands.runner, worktree),
        )
    finally:
        remove_worktree(repo, worktree, env)
    output: TesterOutput | None = outcome.output  # type: ignore[assignment]
    if output is None:
        return TesterResult(outcome, None)
    manifest = HiddenTestManifest(files=_manifest_files(output))
    manifest.red_check = red_check(store, repo, base, commands, manifest, env, test_env_for,
                                   timeout=config.limits.command_timeout_seconds,
                                   max_lines=config.limits.tool_output_max_lines)
    atomic_write_json(store.manifest_json, manifest)
    if output.ui_checks:
        atomic_write_json(store.ui_checks_json, UiChecks(checks=output.ui_checks))
    return TesterResult(outcome, manifest)


def red_check(store: RunStore, repo: Path, base: str, commands: Commands, manifest: HiddenTestManifest,
              env: Mapping[str, str], test_env_for: Callable[[Path], Mapping[str, str]], *, timeout: float,
              max_lines: int) -> RedCheck:
    """Run the hidden tests at the base commit (AC-4.4). A test that already
    passes there does not prove the ticket; it is listed, not dropped."""
    if not commands.test_single or not manifest.files:
        return RedCheck(ran=False)
    worktree = store.red_worktree
    add_detached_worktree(repo, worktree, base, env)
    try:
        copy_hidden(store.hidden_files_dir, manifest, worktree)
        renv = RunEnv(worktree, test_env_for(worktree), timeout, max_lines)
        passes = [r.name for f in manifest.files for r in run_file(commands, renv, f)[1] if r.passed]
    finally:
        remove_worktree(repo, worktree, env)
    return RedCheck(ran=True, unexpected_passes=passes)


def add_detached_worktree(repo: Path, worktree: Path, commit: str, env: Mapping[str, str]) -> None:
    remove_worktree(repo, worktree, env)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo, ["worktree", "add", "-q", "--detach", str(worktree), commit], env)
    link_worktree_deps(repo, worktree)


def remove_worktree(repo: Path, worktree: Path, env: Mapping[str, str]) -> None:
    if worktree.exists():
        run_git(repo, ["worktree", "remove", "--force", str(worktree)], env)
    run_git(repo, ["worktree", "prune"], env)
