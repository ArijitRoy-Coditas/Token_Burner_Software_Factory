"""Opt-in compact Tester protocol (SPEC §23.26), end to end with FakeLLM.

With ``roles.tester.compact: true`` the Tester gets no tools and returns every
hidden test's source in one structured finish; the factory validates it in
memory, writes it under ``hidden_tests/files/`` and keeps the red check, the
executed-coverage final gate and the bounded repair unchanged.
"""

import json
from pathlib import Path

from factory.events import read_events
from factory.models import FinalGateResult, HiddenTestManifest

from tests.e2e_helpers import CALC, run_scenario
from tests.gitfix import git

COMPACT = {"tester": {"compact": True}}
HIDDEN = "test_subtract_hidden.py"
HIDDEN_LINE = "assert subtract(5, 3) == 2"


def _roles_called(store) -> set[str]:
    return {e.role for e in read_events(store.events_jsonl) if e.type == "model_call" and e.role}


def _transcripts(store, role: str) -> str:
    return "".join(p.read_text(errors="replace") for p in store.transcripts_dir.rglob(f"{role}*"))


def test_compact_tester_materializes_hidden_tests_and_the_run_passes(tmp_path: Path) -> None:
    # The fixture sends ``files`` as a JSON-encoded string (as NVIDIA Nemotron does).
    outcome, store, _ = run_scenario(tmp_path, "e2e_compact_tester", roles=COMPACT)
    assert outcome == "done"

    assert "tester" not in _roles_called(store) and "tester_compact" in _roles_called(store)
    first = json.loads(next(store.transcripts_dir.rglob("tester_compact*")).read_text().splitlines()[0])
    assert "test_calc.py" in first["content"] and "assert add(2, 3) == 5" in first["content"]  # base test context

    manifest = HiddenTestManifest.model_validate_json(store.manifest_json.read_text())
    assert [(f.target_path, f.covers) for f in manifest.files] == [(HIDDEN, ["AC-1"])]
    assert manifest.red_check.ran and manifest.red_check.unexpected_passes == []
    assert sorted(p.name for p in store.hidden_files_dir.rglob("*") if p.is_file()) == [HIDDEN]
    assert HIDDEN_LINE in (store.hidden_files_dir / HIDDEN).read_text()

    # Never reachable by the Builder: not in git, not in any worktree, not in its transcript.
    assert git(store.repo_dir, "log", "--all", "--format=%h", "--", HIDDEN).stdout == ""
    assert not list(store.workspace_dir.rglob(HIDDEN))
    assert HIDDEN_LINE not in _transcripts(store, "builder")

    final = FinalGateResult.model_validate_json(store.final_gate_json(1).read_text())
    assert final.passed and [(r.passed, r.covers) for r in final.hidden_tests] == [(True, ["AC-1"])]


def test_compact_tester_fails_closed_on_app_code_broken_and_empty_results(tmp_path: Path) -> None:
    # Attempt 1 tries write_file and returns calc.py (tracked app code) plus a test
    # that does not compile; the repairs fall back to FakeLLM's empty finish.
    outcome, store, base = run_scenario(tmp_path, "e2e_compact_tester_bad", roles=COMPACT)
    assert outcome == "failed"

    state = store.load_state()
    assert state.tester.status == "failed" and state.commits == 0
    assert not store.manifest_json.exists()
    assert not store.hidden_files_dir.exists() or not any(store.hidden_files_dir.rglob("*"))
    assert git(store.repo_dir, "show", f"{base}:calc.py").stdout == CALC
    assert not _roles_called(store) & {"planner", "builder", "reviewer", "fixer", "tester"}

    text = _transcripts(store, "tester_compact")
    assert "not available to role 'tester_compact'" in text  # write_file is denied
    assert "calc.py: not a test file name the pytest runner collects" in text
    assert "a file with this path already exists" in text
    assert "does not compile" in text
    assert "the result is empty" in text


def test_compact_schema_requests_required_coverage_before_source():
    from factory.models import TesterCompactFile

    schema = TesterCompactFile.model_json_schema()
    assert list(schema["properties"]) == ["target_path", "covers", "source"]
    assert set(schema["required"]) == {"target_path", "covers", "source"}
