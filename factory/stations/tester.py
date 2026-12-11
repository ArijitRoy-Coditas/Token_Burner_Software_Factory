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

Opt-in compact protocol (``roles.tester.compact``, §23.26): the Tester gets no
tools, only the spec, criteria, runner and bounded base test context, and
returns each batch's test source in one finish; code validates it in memory with the
same rules, writes it under ``hidden_files_dir``, and continues as above.
"""

import ast
import re
import shutil
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.hidden import (
    AC_IN_NAME,
    HiddenTargetError,
    copy_hidden,
    run_file,
    target_problem,
    uncovered,
)
from factory.gates.integrity import is_test_file, run_git
from factory.gates.runner import RunEnv
from factory.llm.client import LLMClient
from factory.models import (
    Acceptance,
    Commands,
    HiddenTestFile,
    HiddenTestManifest,
    RedCheck,
    TesterCompactFile,
    TesterCompactOutput,
    TesterOutput,
    TesterSingleOutput,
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
                           runner: str, base_worktree: Path | None = None,
                           names_text: str | None = None) -> list[str]:
    """Code checks on the Tester's output (repair messages; empty = ok). With
    ``base_worktree``, a destination that exists at base or runs through a
    symlink is refused (the gate would refuse it too, §23.22)."""
    texts: dict[str, str | None] = {}
    for f in output.files:
        stored = files_root / f.target_path
        texts[f.target_path] = stored.read_text(encoding="utf-8", errors="replace") if stored.is_file() else None
    return _check_files(output, texts, acceptance, runner, base_worktree, names_text)


def _check_files(output: TesterOutput, texts: Mapping[str, str | None], acceptance: Acceptance, runner: str,
                 base_worktree: Path | None, names_text: str | None = None) -> list[str]:
    """The per-file and coverage rules shared by both Tester protocols; ``texts``
    maps each target to its source (None = never written). With ``names_text``
    (spec + acceptance), a Python test may only import names the spec mentions or
    the base code defines (§23.28)."""
    errors: list[str] = []
    known = {c.id for c in acceptance.criteria}
    defined = _base_definitions(base_worktree) if names_text is not None else set()
    for f in output.files:
        text = texts.get(f.target_path)
        if text is None:
            errors.append(f"{f.target_path}: listed in files but never written with write_file")
            continue
        if not is_test_file(f.target_path, runner):  # type: ignore[arg-type]
            errors.append(f"{f.target_path}: not a test file name the {runner} runner collects")
        unknown = [ac for ac in f.covers if ac not in known]
        if unknown:
            errors.append(f"{f.target_path}: covers unknown criteria {', '.join(unknown)}")
        if base_worktree is not None and (problem := target_problem(base_worktree, f.target_path)):
            errors.append(problem)
        if f.target_path.endswith(".py"):
            try:
                ast.parse(text, filename=f.target_path)
            except SyntaxError as exc:
                errors.append(f"{f.target_path}: does not compile (line {exc.lineno}: {exc.msg})")
            else:
                if names_text is not None:
                    errors += invented_imports(f.target_path, text, names_text, defined)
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


# Modules a hidden test may import anything from: the standard library and test tools.
_TEST_LIBS = frozenset({"pytest", "hypothesis", "unittest", "mock", "_pytest"})
_BASE_SCAN_MAX_FILES = 300
_BASE_SCAN_MAX_BYTES = 200_000
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".factory", ".pytest_cache"})


def _base_definitions(base_worktree: Path | None) -> set[str]:
    """Top-level names (def, class, assignment) in the base commit's Python files, bounded."""
    names: set[str] = set()
    if base_worktree is None or not base_worktree.is_dir():
        return names
    seen = 0
    for path in sorted(base_worktree.rglob("*.py")):
        if seen >= _BASE_SCAN_MAX_FILES:
            break
        rel = path.relative_to(base_worktree)
        if any(part in _SKIP_DIRS for part in rel.parts) or path.is_symlink() or not path.is_file():
            continue
        seen += 1
        try:
            if path.stat().st_size > _BASE_SCAN_MAX_BYTES:
                continue
            names |= _top_level_names(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return names


def base_definitions_at(repo: Path, commit: str | None, env: Mapping[str, str]) -> set[str]:
    """The same bounded top-level names, read from ``commit`` with git (no worktree)."""
    if not commit:
        return set()
    listed = run_git(repo, ["ls-tree", "-r", "--name-only", commit], env)
    if listed.returncode:
        return set()
    names: set[str] = set()
    paths = [p for p in listed.stdout.splitlines()
             if p.endswith(".py") and not any(part in _SKIP_DIRS for part in Path(p).parts)]
    for path in paths[:_BASE_SCAN_MAX_FILES]:
        shown = run_git(repo, ["show", f"{commit}:{path}"], env)
        if shown.returncode == 0 and len(shown.stdout) <= _BASE_SCAN_MAX_BYTES:
            names |= _top_level_names(shown.stdout)
    return names


def _top_level_names(source: str) -> set[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def invented_imports(target_path: str, source: str, names_text: str, defined: set[str]) -> list[str]:
    """Repair messages for names a Python hidden test imports from project code
    that neither the spec mentions nor the base code defines: a test of a function
    nobody asked for can never pass (live run 20261211-224221, ``in_range``)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    errors: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module or node.level:
            continue
        root = node.module.split(".")[0]
        if root in sys.stdlib_module_names or root in _TEST_LIBS:
            continue
        for alias in node.names:
            name = alias.name
            if name == "*" or name in defined or re.search(rf"(?<!\w){re.escape(name)}(?!\w)", names_text):
                continue
            errors.append(f"{target_path}: imports {name!r} from {node.module}, but the spec never names it and "
                          "the existing code does not define it; test only the functions and names the spec gives")
    return errors


def validate_compact_output(output: TesterCompactOutput, acceptance: Acceptance, runner: str,
                            base_worktree: Path, names_text: str | None = None) -> list[str]:
    """The compact Tester's finish, checked in memory before anything is written
    (§23.26): the same file, syntax and coverage rules, and never an empty result."""
    if not output.files and not output.ui_checks:
        return ["the result is empty: return files with each test's target_path, source and covers"]
    texts = {f.target_path: f.source for f in output.files}
    return [e.replace("never written with write_file", "has no source")
            for e in _check_files(output.as_tester_output(), texts, acceptance, runner, base_worktree, names_text)]


def materialize_compact(output: TesterCompactOutput, files_root: Path) -> None:
    """Write validated compact sources under ``files_root`` (the hidden-tests
    directory, emptied first: only the Tester writes there). Each target must
    stay inside it; a file is created, never replaced."""
    _materialize_compact_files(output.files, files_root)


def _materialize_compact_files(files: Iterable[TesterCompactFile], files_root: Path) -> None:
    if files_root.exists():
        shutil.rmtree(files_root)
    files_root.mkdir(parents=True)
    root = files_root.resolve()
    for f in files:
        target = files_root / f.target_path
        if not target.resolve().is_relative_to(root) or target.resolve() == root:
            raise HiddenTargetError(f"{f.target_path}: resolves outside the hidden tests directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "x", encoding="utf-8") as handle:
            handle.write(f.source)


TEST_CONTEXT_MAX_LISTED = 40
TEST_CONTEXT_MAX_FILES = 2
TEST_CONTEXT_MAX_LINES = 60
TEST_CONTEXT_MAX_CHARS = 4000
_WORD = re.compile(r"[a-z][a-z0-9]{2,}")


def base_test_context(worktree: Path, runner: str, spec_text: str, env: Mapping[str, str]) -> str:
    """Bounded base-commit test context for the compact Tester: the tracked test
    file names and the head of at most two of them, most relevant to the spec
    first (by shared words in the path). Regular files inside the worktree only."""
    tracked = run_git(worktree, ["ls-files", "-z"], env).stdout.split("\0")
    tests = sorted(p for p in tracked if p and is_test_file(p, runner))  # type: ignore[arg-type]
    if not tests:
        return "(no existing test files at the base commit)"
    words = set(_WORD.findall(spec_text.lower()))
    ranked = sorted(tests, key=lambda p: (-len(words & set(_WORD.findall(p.lower()))), len(p), p))
    root = worktree.resolve()
    parts = ["Existing test files: " + ", ".join(tests[:TEST_CONTEXT_MAX_LISTED])
             + (f" (+{len(tests) - TEST_CONTEXT_MAX_LISTED} more)" if len(tests) > TEST_CONTEXT_MAX_LISTED else "")]
    for rel in ranked[:TEST_CONTEXT_MAX_FILES]:
        path = worktree / rel
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:TEST_CONTEXT_MAX_LINES]
        parts.append(f"--- {rel} (first {len(lines)} lines) ---\n" + "\n".join(lines)[:TEST_CONTEXT_MAX_CHARS])
    return "\n\n".join(parts)


def _manifest_files(output: TesterOutput) -> list[HiddenTestFile]:
    return [HiddenTestFile(target_path=f.target_path, stored_as=f"files/{f.target_path}", covers=f.covers)
            for f in output.files]


def run_tester(client: LLMClient, store: RunStore, config: FactoryConfig, *, repo: Path, base: str,
               spec_text: str, acceptance: Acceptance, acceptance_text: str, repo_map_text: str,
               commands: Commands, env: Mapping[str, str], test_env_for: Callable[[Path], Mapping[str, str]],
               events: EventWriter | None = None) -> TesterResult:
    """Run the Tester at ``base``, validate, red-check and write the manifest."""
    if config.tester_compact():
        return _run_compact(client, store, config, repo=repo, base=base, spec_text=spec_text,
                            acceptance=acceptance, acceptance_text=acceptance_text, commands=commands,
                            env=env, test_env_for=test_env_for, events=events)
    files_root = store.hidden_files_dir
    files_root.mkdir(parents=True, exist_ok=True)
    worktree = store.tester_worktree
    names_text = spec_text + "\n" + acceptance_text
    add_detached_worktree(repo, worktree, base, env)
    try:
        outcome = run_role(
            client=client, store=store, config=config, role="tester",
            model=config.model_for_role("tester"), output_model=TesterOutput,
            template_vars={"spec": spec_text, "acceptance": acceptance_text, "repo_map": repo_map_text},
            workdir=worktree, write_base=files_root, env=env, transcript_ident="tester",
            max_steps=config.limits.agent_max_steps, events=events,
            extra_validate=lambda out: validate_tester_output(  # type: ignore[arg-type]
                out, acceptance, files_root, commands.runner, worktree, names_text),
        )
    finally:
        remove_worktree(repo, worktree, env)
    output: TesterOutput | None = outcome.output  # type: ignore[assignment]
    if output is None:
        return TesterResult(outcome, None)
    return _finish(store, config, repo, base, commands, output, env, test_env_for, outcome)


def compact_batches(acceptance: Acceptance, limit: int = 4, include_ui: bool = True) -> list[Acceptance]:
    """Keep small jobs unchanged; split larger API/logic output to fit finishes.

    The UI-only batch asks for browser checks alone; with ``ui_checks.enabled:
    false`` nothing would ever run them, so it is left out (§23.29)."""
    criteria = [c for c in acceptance.criteria if c.type in ("api", "logic")]
    if len(criteria) <= limit:
        return [acceptance]
    batches = [Acceptance(criteria=criteria[i:i+limit]) for i in range(0, len(criteria), limit)]
    ui = [c for c in acceptance.criteria if c.type == "ui"] if include_ui else []
    return batches + ([Acceptance(criteria=ui)] if ui else [])


def _run_compact(client: LLMClient, store: RunStore, config: FactoryConfig, *, repo: Path, base: str,
                 spec_text: str, acceptance: Acceptance, acceptance_text: str, commands: Commands,
                 env: Mapping[str, str], test_env_for: Callable[[Path], Mapping[str, str]],
                 events: EventWriter | None) -> TesterResult:
    """Generate each bounded batch at the base, then publish one manifest or none."""
    files_root = store.hidden_files_dir
    worktree = store.tester_worktree
    size = config.roles.tester.compact_batch_size if config.roles.tester else 4
    names_text = spec_text + "\n" + acceptance_text
    batches = compact_batches(acceptance, size, include_ui=config.ui_checks.enabled)
    skipped_ui = [c.id for c in acceptance.criteria if c.type == "ui"] if not config.ui_checks.enabled else []
    if skipped_ui and len(batches) > 1:
        from factory.reporting.summary import append_decision

        append_decision(store, "tester", "no UI checks written for " + ", ".join(skipped_ui),
                        "ui_checks.enabled is false in factory.yaml, so no browser check would run; "
                        "these criteria are not verified by the factory")
    add_detached_worktree(repo, worktree, base, env)
    files: dict[str, TesterCompactFile] = {}
    output = TesterOutput()
    previous = None
    try:
        context = base_test_context(worktree, commands.runner, spec_text, env)
        for i, batch in enumerate(batches, 1):
            hook = ""
            if len(batches) > 1:
                ids = ", ".join(c.id for c in batch.criteria)
                hook = (f"Batch {i} of {len(batches)}. Your ONLY acceptance IDs for this call are {ids}. "
                        f"Do not test other IDs in the full spec. Use a unique filename with batch{i} in it; "
                        f"for pytest use test_hidden_batch{i}.py. Keep the test code short, with no docstrings.")

            single = size == 1 and len(batch.criteria) == 1 and batch.criteria[0].type in ("api", "logic")

            def validate(result: TesterCompactOutput | TesterSingleOutput, current: Acceptance = batch) -> list[str]:
                out = result.as_compact() if isinstance(result, TesterSingleOutput) else result
                errors = validate_compact_output(out, current, commands.runner, worktree, names_text)
                errors += [f"{f.target_path}: filename already used by another batch; choose a different test filename"
                           for f in out.files if f.target_path in files]
                return errors

            # Use the exact requirement and source, not Analyst-written sample
            # test code. A malformed example can otherwise be copied verbatim.
            batch_text = (batch.model_dump_json(exclude={"criteria": {"__all__": {"how_to_verify"}}})
                          if size == 1 else acceptance_text if len(batches) == 1 else batch.model_dump_json())
            outcome = run_role(
                client=client, store=store, config=config, role="tester_compact",
                model=config.model_for_role("tester"), output_model=TesterSingleOutput if single else TesterCompactOutput,
                template_vars={"spec": "Use the criterion statement and exact ticket quote only for this isolated test." if single else spec_text,
                               "acceptance": batch_text,
                               "runner": commands.runner, "test_context": context, "batch_instructions": hook,
                               "single_criterion": batch.criteria[0].id if single else None},
                workdir=worktree, write_base=None, env=env,
                transcript_ident="tester" if len(batches) == 1 else f"tester-batch{i}",
                max_steps=config.limits.agent_max_steps, events=events,
                extra_validate=validate,  # type: ignore[arg-type]
            )
            if previous is not None:
                result = outcome.result
                outcome.result = replace(result, steps=previous.steps + result.steps,
                                         tokens_in=previous.tokens_in + result.tokens_in,
                                         tokens_out=previous.tokens_out + result.tokens_out,
                                         cost_usd=previous.cost_usd + result.cost_usd,
                                         duration_s=previous.duration_s + result.duration_s)
            previous = outcome.result
            if outcome.output is None:
                return TesterResult(outcome, None)
            compact = outcome.output.as_compact() if isinstance(outcome.output, TesterSingleOutput) else outcome.output
            assert isinstance(compact, TesterCompactOutput)
            converted = compact.as_tester_output()
            output.files.extend(converted.files)
            output.ui_checks.extend(converted.ui_checks)
            output.notes = "\n".join(x for x in (output.notes, converted.notes) if x)
            files.update({f.target_path: f for f in compact.files})
        _materialize_compact_files(files.values(), files_root)
        if validate_tester_output(output, acceptance, files_root, commands.runner, worktree, names_text):
            shutil.rmtree(files_root)  # fail closed if combined coverage does not validate
            outcome.output = None
            return TesterResult(outcome, None)
    finally:
        remove_worktree(repo, worktree, env)
    return _finish(store, config, repo, base, commands, output, env, test_env_for, outcome)


def _finish(store: RunStore, config: FactoryConfig, repo: Path, base: str, commands: Commands,
            output: TesterOutput, env: Mapping[str, str], test_env_for: Callable[[Path], Mapping[str, str]],
            outcome: AgentOutcome) -> TesterResult:
    """Red check, manifest and UI checks for a validated Tester output."""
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
