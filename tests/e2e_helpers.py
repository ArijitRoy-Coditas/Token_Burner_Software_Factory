"""Shared setup for the end-to-end FakeLLM run (test_e2e_fake, test_resume).

Builds a tiny real pytest repo and a ``fake`` provider config whose scenario is
``e2e`` (fixtures under ``tests/fixtures/fake/e2e/``), so a full run exercises the
real gates, git worktrees and merges with no network and no model API.
"""

from pathlib import Path

from factory.config import FactoryConfig

from tests.gitfix import init_repo

TICKET = """# Add subtract to the calculator

Add a subtract function to the calculator. The subtract function returns a minus b.
"""

CALC = "def add(a, b):\n    return a + b\n"
TEST_CALC = "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"


def make_repo(path: Path) -> str:
    """A pytest repo with one passing test. Returns the base commit sha."""
    return init_repo(path, {
        "calc.py": CALC,
        "test_calc.py": TEST_CALC,
        "conftest.py": "",  # makes detect_runner pick pytest and puts the root on sys.path
    })


def make_ticket(path: Path) -> Path:
    path.write_text(TICKET, encoding="utf-8")
    return path


def make_config(tmp_path: Path, scenario: str = "e2e", limits: dict[str, int] | None = None,
                roles: dict[str, object] | None = None, extra: dict[str, object] | None = None) -> FactoryConfig:
    data: dict[str, object] = {
        "team": "agent-grid",
        "home": str(tmp_path / "home"),
        "providers": {"fake": {"type": "fake", "scenario": scenario}},
        "models": {"m": {"provider": "fake", "id": "fake/m", "context": 16000}},
        "default": {"model": "m"},
    }
    if limits:
        data["limits"] = limits
    if roles:
        data["roles"] = roles
    if extra:
        data.update(extra)
    return FactoryConfig.model_validate(data)


def run_scenario(tmp_path: Path, scenario: str, limits: dict[str, int] | None = None,
                 roles: dict[str, object] | None = None, extra: dict[str, object] | None = None):
    """Start and run a fresh FakeLLM run; returns (outcome, store, source repo base sha)."""
    from factory.llm.client import LLMClient
    from factory.orchestrator import Orchestrator
    from factory.runstore import RunStore

    source = tmp_path / "source"
    base = make_repo(source)
    ticket = make_ticket(tmp_path / "ticket.md")
    # Nobody answers the Analyst's questions in these runs (§23.45): they are not asked
    # and the recommended default holds, instead of waiting 10 real minutes.
    config = make_config(tmp_path, scenario, {"max_questions": 0, **(limits or {})}, roles, extra)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=ticket, repo_source=source, skip_doctor=True)
        outcome = orch.run()
    return outcome, RunStore.open(config.home_path(), orch.store.run_id), base
