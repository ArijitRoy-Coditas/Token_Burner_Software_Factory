"""Change request sent in mid-run (SPEC §5.3, FR-22): absorbed into the same run,
merged work kept, only the remaining work re-planned and built; reported as a
human input."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.changes import archive_dir, next_change, submit_change
from factory.cli import app
from factory.events import read_events
from factory.llm.client import LLMClient
from factory.models import Plan
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore, read_model

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.gitfix import git

CR = "Also add a multiply function. The multiply function returns a times b."


def test_change_request_after_done_is_absorbed_on_resume(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    config = make_config(tmp_path, "e2e_change")
    with LLMClient(config) as client:  # one client: FakeLLM call counters continue
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "ticket.md"),
                                  repo_source=source, skip_doctor=True)
        assert orch.run() == "done"
        store = orch.store
        assert submit_change(store, CR) == 1

        orch2 = Orchestrator.resume(config, client, store.run_id, skip_doctor=True)
        assert orch2.run() == "done"

    state = store.load_state()
    assert [(t.id, t.status) for t in state.tasks] == [("T1", "merged"), ("T2", "merged")]
    assert state.commits == 2 and state.change_requests == 1
    assert "## Change request 1" in Path(store.ticket_md).read_text(encoding="utf-8")
    assert [t.id for t in read_model(store.plan_json, Plan).tasks] == ["T1", "T2"]
    assert (archive_dir(store, 1) / "spec.md").exists() and (archive_dir(store, 1) / "plan.json").exists()
    calc = git(store.repo_dir, "show", "HEAD:calc.py").stdout
    assert "def subtract" in calc and "def multiply" in calc
    assert next_change(store, state.change_requests) is None
    [ev] = [e for e in read_events(store.events_jsonl) if e.type == "change_request"]
    assert ev.detail["n"] == 1 and ev.detail["from_phase"] == "done"
    summary = Path(store.summary_md).read_text(encoding="utf-8")
    assert "change_request: CR-1" in summary and "resume: resumed" in summary
    assert "absorbed change request 1" in Path(store.decisions_md).read_text(encoding="utf-8")


def test_absorb_drops_unmerged_tasks_and_is_idempotent(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    config = make_config(tmp_path, "e2e")
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "ticket.md"),
                                  repo_source=source, skip_doctor=True)
        orch._stop_requested = lambda: orch.state.phase == "building"  # type: ignore[method-assign]
        assert orch.run() == "stopped"
        submit_change(orch.store, CR)
        assert orch._absorb_change() is True
        assert orch._absorb_change() is False  # already absorbed

    state = orch.store.load_state()
    assert state.phase == "analysing" and state.tasks == [] and state.change_requests == 1
    assert not orch.store.plan_json.exists()
    assert Path(orch.store.ticket_md).read_text(encoding="utf-8").count("## Change request 1") == 1
    assert orch._replan_inputs() == ([], 2)  # T1 never merged; new tasks start at T2


def test_empty_change_request_refused(tmp_path: Path) -> None:
    store = RunStore(tmp_path, "20261212-090000-pricing-a3f9")
    store.ensure_layout()
    with pytest.raises(ValueError):
        submit_change(store, "  \n")


def test_cli_change_saves_the_request(tmp_path: Path) -> None:
    from tests.report_helpers import make_store, save_state

    store = make_store(tmp_path / "home")
    save_state(store, phase="building", station="build")
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(f"team: t\nhome: {(tmp_path / 'home').as_posix()}\nproviders: {{f: {{type: fake}}}}\n"
                   "models: {m: {provider: f, id: fake/m, context: 16000}}\ndefault: {model: m}\n",
                   encoding="utf-8")
    cr = tmp_path / "cr.md"
    cr.write_text(CR, encoding="utf-8")
    result = CliRunner().invoke(app, ["change", store.run_id, str(cr), "--config", str(cfg)])
    assert result.exit_code == 0, result.output
    assert next_change(store, 0) == (1, CR + "\n")
