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


def test_compact_batches_preserve_every_testable_id_and_keep_small_runs_unchanged():
    from factory.models import Acceptance, AcceptanceCriterion
    from factory.stations.tester import compact_batches

    def ac(n, kind="logic"):
        return AcceptanceCriterion(id=f"AC-{n}", statement="requirement", type=kind,
                                   source_quote="requirement" if n else None, how_to_verify="test")

    compact = Acceptance(criteria=[ac(1), ac(0, "non_functional")])
    assert compact_batches(compact) == [compact]
    large = Acceptance(criteria=[ac(n) for n in range(1, 11)] + [ac(11, "ui"), ac(0, "non_functional")])
    assert [[c.id for c in batch.criteria] for batch in compact_batches(large)] == [
        ["AC-1", "AC-2", "AC-3", "AC-4"], ["AC-5", "AC-6", "AC-7", "AC-8"],
        ["AC-9", "AC-10"], ["AC-11"],
    ]


def test_compact_multibatch_materializes_only_after_all_batches_validate(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from factory.engines.base import AgentResult
    from factory.models import Acceptance, AcceptanceCriterion, Commands, TesterCompactOutput
    from factory.stations import tester
    from factory.stations.agents import AgentOutcome
    from tests.e2e_helpers import make_config

    store = SimpleNamespace(hidden_files_dir=tmp_path / "hidden", tester_worktree=tmp_path / "base")
    store.tester_worktree.mkdir()
    ac = Acceptance(criteria=[AcceptanceCriterion(
        id=f"AC-{n}", statement="behavior", type="logic", source_quote="behavior", how_to_verify="test",
    ) for n in range(1, 6)])
    for name in ("add_detached_worktree", "remove_worktree"):
        monkeypatch.setattr(tester, name, lambda *args: None)
    monkeypatch.setattr(tester, "base_test_context", lambda *args: "no existing tests")
    seen = []

    def fake_role(**kw):
        assert not store.hidden_files_dir.exists()
        batch = Acceptance.model_validate_json(kw["template_vars"]["acceptance"])
        ids = [c.id for c in batch.criteria]
        seen.append(ids)
        body = "\n".join(f"def test_ac_{n[3:]}_result():\n    assert 1 == 1\n" for n in ids)
        out = TesterCompactOutput.model_validate({"files": [
            {"target_path": f"test_batch{len(seen)}.py", "covers": ids, "source": body},
        ]})
        assert kw["extra_validate"](out) == []
        return AgentOutcome(AgentResult("done", out, tmp_path / "trace", 1, 10, 5, 0, 0.1, None), out)

    def fake_finish(_store, _cfg, _repo, _base, _cmd, output, *_rest):
        assert [f.target_path for f in output.files] == ["test_batch1.py", "test_batch2.py"]
        assert sorted(f.name for f in store.hidden_files_dir.iterdir()) == ["test_batch1.py", "test_batch2.py"]
        assert _rest[-1].result.tokens_in == 20
        return "verified"

    monkeypatch.setattr(tester, "run_role", fake_role)
    monkeypatch.setattr(tester, "_finish", fake_finish)
    assert tester._run_compact(
        None, store, make_config(tmp_path, roles=COMPACT), repo=tmp_path, base="base",
        spec_text="behavior", acceptance=ac, acceptance_text=ac.model_dump_json(),
        commands=Commands(runner="pytest"), env={}, test_env_for=lambda _p: {}, events=None,
    ) == "verified"
    assert seen == [["AC-1", "AC-2", "AC-3", "AC-4"], ["AC-5"]]


def test_compact_profile_can_use_single_criterion_batches(tmp_path):
    from factory.models import Acceptance, AcceptanceCriterion
    from factory.stations.tester import compact_batches
    from tests.e2e_helpers import make_config

    cfg = make_config(tmp_path, roles={"tester": {"compact": True, "compact_batch_size": 1}})
    criteria = [AcceptanceCriterion(id=f"AC-{n}", statement="behavior", type="logic",
                                   source_quote="behavior", how_to_verify="test") for n in (1, 2)]
    batch_size = cfg.roles.tester.compact_batch_size
    assert [b.criteria for b in compact_batches(Acceptance(criteria=criteria), batch_size)] == [
        criteria[:1], criteria[1:],
    ]


def test_single_criterion_finish_is_flat_and_converts_to_strict_coverage():
    from factory.models import TesterSingleOutput

    schema = TesterSingleOutput.model_json_schema()
    assert set(schema["required"]) == {"target_path", "criterion_id", "source"}
    assert all(p["type"] == "string" for p in schema["properties"].values())
    out = TesterSingleOutput(target_path="test_one.py", criterion_id="AC-3", source="def test_one(): pass")
    assert out.as_compact().files[0].covers == ["AC-3"]


def test_ui_batch_is_left_out_when_ui_checks_are_disabled():
    """Live run 20261211-231323: with ui_checks disabled the UI-only batch still ran,
    the model mangled its files/ui_checks JSON three times and the whole run failed (§23.29)."""
    from factory.models import Acceptance, AcceptanceCriterion
    from factory.stations.tester import compact_batches

    def crit(n: int, kind: str) -> AcceptanceCriterion:
        return AcceptanceCriterion(id=f"AC-{n}", statement="behavior", type=kind,
                                   source_quote="behavior", how_to_verify="test")

    acceptance = Acceptance(criteria=[crit(1, "api"), crit(2, "logic"), crit(3, "ui")])
    with_ui = compact_batches(acceptance, 1)
    without_ui = compact_batches(acceptance, 1, include_ui=False)
    assert [[c.id for c in b.criteria] for b in with_ui] == [["AC-1"], ["AC-2"], ["AC-3"]]
    assert [[c.id for c in b.criteria] for b in without_ui] == [["AC-1"], ["AC-2"]]
