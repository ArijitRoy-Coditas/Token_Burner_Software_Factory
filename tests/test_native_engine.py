"""The native agent loop (SPEC §8.2) driven by FakeLLM: a builder edits a file,
finish repairs, denial limit, and the step budget."""

import json
from pathlib import Path

from factory.config import FactoryConfig
from factory.engines.base import AgentJob
from factory.engines.native import NativeEngine
from factory.llm.client import LLMClient
from factory.llm.fake import FakeLLM
from factory.models import BuilderOutput
from factory.tools.context import ToolContext
from factory.tools.registry import tools_for_role

SCENARIO = "m2"


def write_fixture(root: Path, role: str, n: int, reply: dict) -> None:
    folder = root / SCENARIO
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{role}-{n}.json").write_text(json.dumps(reply), encoding="utf-8")


def tool(tool_name: str, **arguments: object) -> dict:
    return {"name": tool_name, "arguments": arguments}


def make_client(tmp_path: Path, fixtures: Path) -> LLMClient:
    config = FactoryConfig.model_validate({
        "team": "t",
        "home": str(tmp_path / "home"),
        "providers": {"fake": {"type": "fake", "scenario": SCENARIO}},
        "models": {"m": {"provider": "fake", "id": "fake/m", "context": 8000}},
        "default": {"model": "m"},
    })
    client = LLMClient(config)
    client._fakes["fake"] = FakeLLM(SCENARIO, root=fixtures)
    return client


def builder_job(repo: Path, out: Path | None = None) -> AgentJob:
    return AgentJob(
        role="builder", run_id=None, task_id="T1", model="m",
        system_prompt="You are the builder.", user_prompt="Change app.py.",
        workdir=repo, write_base=repo, tools=tools_for_role("builder"),
        max_steps=10, output_model=BuilderOutput, output_path=out,
        transcript_path=repo.parent / "transcript.jsonl",
    )


def engine_for(client: LLMClient, **ctx_kw: object) -> NativeEngine:
    def factory(job: AgentJob) -> ToolContext:
        return ToolContext(job=job, env={"PATH": "/usr/bin:/bin"}, **ctx_kw)

    return NativeEngine(client, factory)


def test_builder_edits_a_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("value = old\n")
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {
        "tool_calls": [tool("edit_file", path="app.py", search="old", replace="new")],
    })
    write_fixture(fixtures, "builder", 2, {
        "tool_calls": [tool("finish", status="done", summary="changed app.py", files_changed=["app.py"])],
    })
    out = repo / "report.json"
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo, out))

    assert result.status == "done"
    assert isinstance(result.output, BuilderOutput) and result.output.files_changed == ["app.py"]
    assert (repo / "app.py").read_text() == "value = new\n"
    assert out.exists() and json.loads(out.read_text())["status"] == "done"
    # the transcript captured the conversation
    lines = (tmp_path / "transcript.jsonl").read_text().splitlines()
    assert len(lines) >= 4  # system, user, assistant, tool result...


def test_invalid_finish_is_repaired_then_gives_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    for n in (1, 2, 3):  # invalid: missing required 'status'
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("finish", summary="oops")]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))
    assert result.status == "invalid_output"
    assert result.steps == 3  # one first attempt + two repairs


def test_repeated_denials_end_the_job(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    for n in range(1, 6):  # run with no commands configured -> denied each time
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("run", name="build")]})
    result = engine_for(make_client(tmp_path, fixtures), commands=None).run(builder_job(repo))
    assert result.status == "error" and "denied" in (result.error or "")
    assert result.steps == 5


def test_step_budget_is_enforced(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x\n")
    fixtures = tmp_path / "fx"
    for n in (1, 2):
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("read_file", path="a.py")]})
    job = builder_job(repo)
    job.max_steps = 2
    result = engine_for(make_client(tmp_path, fixtures)).run(job)
    assert result.status == "budget_exceeded" and result.steps == 2


def test_nudge_when_no_tool_call(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"content": "I am thinking out loud."})
    write_fixture(fixtures, "builder", 2, {
        "tool_calls": [tool("finish", status="done", summary="done")],
    })
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))
    assert result.status == "done" and result.steps == 2


# --- context budget for small windows (§8.2) ------------------------------------


def _small_window_client(tmp_path: Path, fixtures: Path, *, context: int, tpm: int | None = None) -> LLMClient:
    provider: dict = {"type": "fake", "scenario": SCENARIO}
    if tpm is not None:
        provider["tokens_per_minute"] = tpm
    config = FactoryConfig.model_validate({
        "team": "t", "home": str(tmp_path / "home"),
        "providers": {"fake": provider},
        "models": {"m": {"provider": "fake", "id": "fake/m", "context": context, "max_tokens": 256}},
        "default": {"model": "m"},
    })
    client = LLMClient(config)
    client._fakes["fake"] = FakeLLM(SCENARIO, root=fixtures)
    return client


def _messages(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "transcript.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_tool_result_cap_scales_with_the_window(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "big.py").write_text("".join(f"line_{i} = {i}\n" for i in range(400)))
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path="big.py")]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("finish", status="done", summary="s")]})
    # tokens_per_minute 4000 < context: budget 2800 tokens, one result ≤ 2800 chars
    client = _small_window_client(tmp_path, fixtures, context=128000, tpm=4000)
    engine_for(client, read_file_max_lines=400).run(builder_job(repo))
    [result] = [m for m in _messages(tmp_path) if m["role"] == "tool"][:1]
    assert "truncated" in result["content"] and "smaller line range" in result["content"]
    assert len(result["content"]) < 2800 + 200


def test_old_write_payloads_and_results_are_trimmed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    body = "x = 1\n" * 300  # ~1800 chars
    for n in range(1, 5):
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("write_file", path=f"f{n}.py", content=body)]})
    write_fixture(fixtures, "builder", 5, {"tool_calls": [tool("finish", status="done", summary="s")]})
    client = _small_window_client(tmp_path, fixtures, context=3000)  # budget 2100 tokens
    engine = engine_for(client)
    seen: list[list[dict]] = []
    real_chat = engine._chat
    engine._chat = lambda job, messages, schemas: (seen.append([dict(m) for m in messages]),  # type: ignore[method-assign]
                                                   real_chat(job, messages, schemas))[1]
    assert engine.run(builder_job(repo)).status == "done"
    first = seen[-1][2]  # the first assistant turn, sent again with the last request
    args = json.loads(first["tool_calls"][0]["function"]["arguments"])
    assert args["path"] == "f1.py" and args["content"] == f"[trimmed: {len(body)} characters]"
    assert all((repo / f"f{n}.py").read_text() == body for n in range(1, 5))  # the files themselves are whole
