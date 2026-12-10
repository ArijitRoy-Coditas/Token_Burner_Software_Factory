from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.cli import app
from factory.engines.base import AgentJob, AgentResult, Engine
from factory.models import BuilderOutput

ROOT = Path(__file__).resolve().parent.parent
runner = CliRunner()


def test_help_lists_all_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("doctor", "setup-repo", "run", "answer", "stop", "dashboard", "eval", "status"):
        assert command in result.output


def test_doctor_reports_config_errors_with_exit_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_MAIN_KEY", raising=False)
    monkeypatch.delenv("FACTORY_SECOND_KEY", raising=False)
    result = runner.invoke(app, ["doctor", "--config", str(ROOT / "factory.yaml.example")])
    assert result.exit_code == 2
    assert "FACTORY_MAIN_KEY" in result.output and "FACTORY_SECOND_KEY" in result.output


def test_doctor_does_not_pass_until_checks_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_MAIN_KEY", "main-key-value-123")
    monkeypatch.setenv("FACTORY_SECOND_KEY", "second-key-value-456")
    result = runner.invoke(app, ["doctor", "--config", str(ROOT / "factory.yaml.example")])
    assert result.exit_code == 2
    assert "config OK" in result.output
    assert "checks not implemented yet" in result.output


@pytest.mark.parametrize(
    "args",
    [["answer", "r", "Q1", "B"], ["stop", "r"], ["status", "r"], ["dashboard", "--run", "r"],
     ["doctor"], ["run"], ["eval"]],
)
def test_commands_accept_config_option(args: list[str], tmp_path: Path) -> None:
    result = runner.invoke(app, [*args, "--config", str(tmp_path / "factory.yaml")])
    assert "No such option" not in result.output
    assert result.exit_code in (1, 2)


def test_stub_commands_say_not_implemented() -> None:
    result = runner.invoke(app, ["status", "20261212-143005-pricing-a3f9"])
    assert result.exit_code == 1
    assert "not implemented" in result.output


class EchoEngine:
    def run(self, job: AgentJob) -> AgentResult:
        output = BuilderOutput(status="done", summary=job.user_prompt)
        return AgentResult("done", output, job.workdir / "t.jsonl", 1, 10, 2, 0.0, 0.1, None)


def test_engine_protocol(tmp_path: Path) -> None:
    job = AgentJob(
        role="builder", run_id="r", task_id="T1", model="strong", system_prompt="s", user_prompt="hello",
        workdir=tmp_path, write_base=tmp_path, tools=["read_file", "finish"], max_steps=40,
        output_model=BuilderOutput, output_path=None,
    )
    engine = EchoEngine()
    assert isinstance(engine, Engine)
    result = engine.run(job)
    assert result.status == "done" and result.output is not None
    assert not job.read_only
