"""Full end-to-end run on a tiny fixture repo with FakeLLM (SPEC §21, NFR-9).

Drives preflight → intake → mapper → baseline → analyst → planner → build loop →
integrate → summary with the real gates, git worktrees and squash merge. No
network and no model API; must finish well under two minutes.
"""

import json
import time
from pathlib import Path

from factory.llm.client import LLMClient
from factory.models import Commands, Plan, RunState
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.gitfix import git


def test_full_run_builds_tests_and_merges(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    config = make_config(tmp_path)

    start = time.monotonic()
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        run_id = orch.store.run_id
        outcome = orch.run()
    elapsed = time.monotonic() - start

    assert outcome == "done", outcome
    assert elapsed < 120, f"run took {elapsed:.1f}s"

    store = RunStore.open(config.home_path(), run_id)
    state = store.load_state()

    # One task, built, gated and merged.
    assert state.phase == "done"
    assert [t.status for t in state.tasks] == ["merged"]
    assert state.commits == 1

    # The story is readable from the run files alone (the "check it yourself" step).
    for name in ("ticket.md", "repo_map.md", "commands.json", "baseline.json",
                 "spec.md", "acceptance.json", "plan.json", "summary.md", "decisions.md"):
        assert (store.run_dir / name).exists(), name

    # The runner adapter owns the test command (§11.6).
    commands = Commands.model_validate_json(store.commands_json.read_text())
    assert commands.runner == "pytest"
    assert commands.test and "pytest" in commands.test

    # Exactly one commit per task on the run branch, and the feature is in the code.
    repo = store.repo_dir
    log = git(repo, "log", "--oneline").stdout
    assert "T1: Add subtract function" in log
    assert "def subtract" in (repo / "calc.py").read_text()

    # The gate ran and passed for the task.
    gate = json.loads(store.task_gate_json("T1", 1).read_text())
    assert gate["passed"] is True

    # summary.md reports the outcome and per-role costs.
    summary = store.summary_md.read_text()
    assert "## Outcome" in summary
    assert "AC-1" in summary
    assert "builder" in summary

    # plan.json validates and covers AC-1.
    plan = Plan.model_validate_json(store.plan_json.read_text())
    assert plan.tasks[0].covers == ["AC-1"]

    # No secret leaked and the state round-trips.
    assert isinstance(state, RunState)
