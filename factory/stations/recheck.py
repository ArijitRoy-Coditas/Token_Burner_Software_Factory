"""Disputed hidden tests (SPEC §11.7 step 8, §23.28).

When the Fixer flags a failing hidden test as possibly contradicting the spec,
the Tester re-checks that test's file once, from the spec only: it sees the spec,
the criteria the file covers, the file's own source and the failing test names
with their exception kind. It never sees the implementation, nor the actual
values the implementation produced (the JUnit assertion text), so it cannot
"fix" a correct test to match wrong code. It keeps the file or returns a complete
rewrite, validated like any hidden test before it replaces the stored file. Each
file is re-checked at most once per run (``hidden_tests/rechecks.json``); hidden
tests are never dropped.
"""

import ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from factory.config import FactoryConfig
from factory.events import EventWriter
from factory.gates.hidden import AC_IN_NAME, failure_kind
from factory.llm.client import LLMClient
from factory.models import (
    Acceptance,
    Contract,
    HiddenTestFile,
    HiddenTestManifest,
    HiddenTestResult,
    TesterRecheckOutput,
)
from factory.runstore import RunStore, atomic_write_json, read_model_or_none
from factory.stations.agents import AgentOutcome, run_role
from factory.stations.tester import invented_imports

FAILURES_MAX = 10


class RecheckRecord(Contract):
    target_path: str
    decision: str
    reason: str
    tests: list[str] = []


class Rechecks(Contract):
    """hidden_tests/rechecks.json: every file re-checked so far (once each)."""

    files: list[RecheckRecord] = []


@dataclass
class RecheckResult:
    target_path: str
    outcome: AgentOutcome
    decision: str | None  # "keep", "rewritten", or None when the job produced no valid answer


def rechecks_path(store: RunStore) -> Path:
    return store.hidden_tests_dir / "rechecks.json"


def load_rechecks(store: RunStore) -> Rechecks:
    return read_model_or_none(rechecks_path(store), Rechecks) or Rechecks()


def disputed_files(suspects: Iterable[str], results: Sequence[HiddenTestResult],
                   manifest: HiddenTestManifest, already: Iterable[str]) -> dict[str, list[HiddenTestResult]]:
    """Map the Fixer's suspect names to failing hidden test results, grouped by file.
    A suspect matches a failing test whose name equals it or contains it (or the
    reverse); files already re-checked are left out."""
    by_target = {f.target_path: f for f in manifest.files}
    done = set(already)
    grouped: dict[str, list[HiddenTestResult]] = {}
    failing = [r for r in results if not r.passed]
    for suspect in (s.strip() for s in suspects):
        if not suspect:
            continue
        for r in failing:
            if not (r.name == suspect or suspect in r.name or r.name in suspect):
                continue
            target = r.file or _file_by_stem(r.name, by_target)
            if target in by_target and target not in done and r not in grouped.get(target, []):
                grouped.setdefault(target, []).append(r)
    return grouped


def _file_by_stem(test_id: str, by_target: dict[str, HiddenTestFile]) -> str | None:
    parts = {p for p in test_id.replace("::", " ").replace("/", " ").split() if p}
    hits = [t for t in by_target if Path(t).stem in parts]
    return hits[0] if len(hits) == 1 else None


def validate_rewrite(output: TesterRecheckOutput, f: HiddenTestFile, old_source: str, names_text: str,
                     defined: set[str]) -> list[str]:
    """Repair messages for a rewritten file (empty = ok); a kept file needs none."""
    if output.decision != "rewritten":
        return []
    source = output.source or ""
    errors: list[str] = []
    if source.strip() == old_source.strip():
        errors.append("source is unchanged: either keep the test or change the wrong assertions")
    if f.target_path.endswith(".py"):
        try:
            ast.parse(source, filename=f.target_path)
        except SyntaxError as exc:
            return [f"source does not compile (line {exc.lineno}: {exc.msg})"]
        errors += invented_imports(f.target_path, source, names_text, defined)
    if len(f.covers) > 1:
        named = {f"AC-{n}" for n in AC_IN_NAME.findall(source)}
        missing = [ac for ac in f.covers if ac not in named]
        if missing:
            errors.append("this file covers several criteria, so each test name must carry its AC id; "
                          "none names " + ", ".join(missing))
    elif not AC_IN_NAME.search(source) and AC_IN_NAME.search(old_source):
        errors.append(f"keep the AC id ({f.covers[0]}) in the test names")
    return errors


def run_recheck(client: LLMClient, store: RunStore, config: FactoryConfig, *, f: HiddenTestFile,
                failing: Sequence[HiddenTestResult], spec_text: str, acceptance: Acceptance,
                runner: str, defined: set[str], events: EventWriter | None = None) -> RecheckResult:
    """Re-check one disputed hidden file; a valid rewrite replaces the stored file."""
    stored = store.hidden_tests_dir / f.stored_as
    old_source = stored.read_text(encoding="utf-8", errors="replace")
    covered = Acceptance(criteria=[c for c in acceptance.criteria if c.id in f.covers])
    acceptance_text = covered.model_dump_json(indent=2)
    names_text = spec_text + "\n" + acceptance.model_dump_json()
    failures = "\n".join(f"- {r.name}: {failure_kind(r.message)}" for r in failing[:FAILURES_MAX])
    outcome = run_role(
        client=client, store=store, config=config, role="tester_recheck",
        model=config.model_for_role("tester"), output_model=TesterRecheckOutput,
        template_vars={"spec": spec_text, "acceptance": acceptance_text, "runner": runner,
                       "target_path": f.target_path, "source": old_source, "failures": failures},
        workdir=store.hidden_tests_dir, write_base=None, env={}, transcript_ident=Path(f.target_path).stem,
        max_steps=config.limits.agent_max_steps, events=events, finish_only=True,
        extra_validate=lambda out: validate_rewrite(out, f, old_source, names_text, defined),  # type: ignore[arg-type]
    )
    output: TesterRecheckOutput | None = outcome.output  # type: ignore[assignment]
    if output is None:
        return RecheckResult(f.target_path, outcome, None)
    if output.decision == "rewritten":
        tmp = stored.with_name(stored.name + ".recheck")
        tmp.write_text(output.source or "", encoding="utf-8")
        tmp.replace(stored)
    record = RecheckRecord(target_path=f.target_path, decision=output.decision, reason=output.reason[:500],
                           tests=[r.name for r in failing])
    rechecks = load_rechecks(store)
    rechecks.files.append(record)
    atomic_write_json(rechecks_path(store), rechecks)
    if events is not None:
        events.emit("decision", station="final_gate", role="tester_recheck",
                    detail={"hidden_recheck": f.target_path, "decision": output.decision})
    return RecheckResult(f.target_path, outcome, output.decision)
