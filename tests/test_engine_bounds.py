"""Engine bounds from live run 20261212-021553 (SPEC §23.40): the Mapper sent 70+
read_file calls per reply with made-up line ranges, re-read the same files, and
ran out of steps without finishing. Calls per step, repeated reads, distinct
files read, and the last steps are now bounded in code."""

import json
from pathlib import Path
from typing import Any

from factory.engines.base import AgentJob
from factory.engines.native import (
    ALREADY_HAVE,
    FINISH_NAME,
    MAX_READS_OF_SAME_CALL,
    NativeEngine,
    READ_TOO_OFTEN,
    _State,
)
from factory.llm.client import ToolCall
from tests.test_native_engine import builder_job, engine_for, make_client, tool, write_fixture

FINISH = tool("finish", status="done", summary="done")


def _repo(tmp_path: Path, *names: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in names:
        (repo / name).write_text(f"# {name}\n", encoding="utf-8")
    return repo


def _tool_results(tmp_path: Path) -> list[str]:
    lines = (tmp_path / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    return [r["content"] for r in map(json.loads, lines) if r.get("role") == "tool"]


def _user_notes(tmp_path: Path) -> list[str]:
    lines = (tmp_path / "transcript.jsonl").read_text(encoding="utf-8").splitlines()
    return [r["content"] for r in map(json.loads, lines) if r.get("role") == "user"][1:]


def test_calls_beyond_the_per_step_cap_are_not_run(tmp_path: Path) -> None:
    names = [f"f{i}.py" for i in range(10)]
    repo = _repo(tmp_path, *names)
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path=n) for n in names]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [FINISH]})
    job = builder_job(repo)
    job.max_calls_per_step = 8
    result = engine_for(make_client(tmp_path, fixtures)).run(job)

    assert result.status == "done"
    results = _tool_results(tmp_path)
    assert all(r.startswith("f") for r in results[:8])  # "f0.py (lines 1-1 of 1)" ...
    assert all(r.startswith("Not run: at most 8 tool calls") for r in results[8:10])


def test_finish_in_a_long_reply_is_still_handled(tmp_path: Path) -> None:
    names = [f"f{i}.py" for i in range(10)]
    repo = _repo(tmp_path, *names)
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path=n) for n in names] + [FINISH]})
    job = builder_job(repo)
    job.max_calls_per_step = 3
    result = engine_for(make_client(tmp_path, fixtures)).run(job)
    assert result.status == "done" and result.steps == 1


def test_a_read_already_in_context_is_not_run_again(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "a.py", "b.py")
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path="a.py")]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("read_file", path="b.py")]})
    write_fixture(fixtures, "builder", 3, {"tool_calls": [tool("read_file", path="./a.py")]})
    write_fixture(fixtures, "builder", 4, {"tool_calls": [FINISH]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))

    assert result.status == "done"
    assert _tool_results(tmp_path)[2] == ALREADY_HAVE


def test_a_write_forgets_earlier_reads(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "a.py")
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path="a.py")]})
    write_fixture(fixtures, "builder", 2, {
        "tool_calls": [tool("edit_file", path="a.py", search="# a.py", replace="# changed")]})
    write_fixture(fixtures, "builder", 3, {"tool_calls": [tool("read_file", path="a.py")]})
    write_fixture(fixtures, "builder", 4, {"tool_calls": [FINISH]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))

    assert result.status == "done"
    assert "# changed" in _tool_results(tmp_path)[2]


def test_a_trimmed_read_may_run_once_more_then_is_refused() -> None:
    engine = NativeEngine.__new__(NativeEngine)
    job = AgentJob(role="mapper", run_id=None, task_id=None, model="m", system_prompt="", user_prompt="",
                   workdir=Path("."), write_base=None, tools=["read_file"], max_steps=10,
                   output_model=None, output_path=None)
    call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.py"}')
    sig = 'read_file{"path": "a.py"}'
    state = _State(messages=[{"role": "tool", "tool_call_id": "c0", "content": "[trimmed: read_file]"}])
    state.seen_reads[sig] = (0, 1)
    assert engine._bounded(job, state, call, sig, 1) is None  # trimmed, fetched once: may run again
    state.seen_reads[sig] = (0, 2)
    assert engine._bounded(job, state, call, sig, 1) == READ_TOO_OFTEN.format(times=2)


def test_distinct_files_read_are_capped(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "a.py", "b.py", "c.py")
    (repo / "a.py").write_text("1\n2\n3\n", encoding="utf-8")
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [
        tool("read_file", path="a.py", start_line=1, end_line=1),
        tool("read_file", path="b.py"),
        tool("read_file", path="c.py"),
        tool("read_file", path="a.py", start_line=2, end_line=3),
    ]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [FINISH]})
    job = builder_job(repo)
    job.max_files_read = 2
    result = engine_for(make_client(tmp_path, fixtures)).run(job)

    assert result.status == "done"
    results = _tool_results(tmp_path)
    assert results[2].startswith("Not run: you have read 2 files")
    assert results[3].startswith("a.py (lines 2-3")  # a file already opened may still be read


def test_last_steps_warn_and_the_last_offers_only_finish(tmp_path: Path) -> None:
    repo = _repo(tmp_path, *(f"f{i}.py" for i in range(3)))
    fixtures = tmp_path / "fx"
    for n in range(1, 3):
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("read_file", path=f"f{n}.py")]})
    write_fixture(fixtures, "builder", 3, {"tool_calls": [FINISH]})
    engine = engine_for(make_client(tmp_path, fixtures))
    offered: list[list[str]] = []
    chat = engine._chat

    def spy(job: AgentJob, messages: list, schemas: list[dict[str, Any]]):  # type: ignore[no-untyped-def]
        offered.append([s["function"]["name"] for s in schemas])
        return chat(job, messages, schemas)

    engine._chat = spy  # type: ignore[method-assign]
    job = builder_job(repo)
    job.max_steps = 3
    result = engine.run(job)

    assert result.status == "done" and result.steps == 3
    assert len(offered[0]) > 1 and len(offered[1]) > 1
    assert offered[2] == [FINISH_NAME]
    notes = _user_notes(tmp_path)
    assert notes == [
        "Step budget: 2 step(s) left. Call finish now with what you have; "
        "on the last step only the finish tool is offered.",
        "Step budget: 1 step(s) left. Call finish now with what you have; "
        "on the last step only the finish tool is offered.",
    ]


def test_live_run_pattern_now_finishes(tmp_path: Path) -> None:
    """Replay of the failure: replies of dozens of past-the-end reads of one file,
    then the model finishes once only finish is offered."""
    repo = _repo(tmp_path, "checks.py")
    fixtures = tmp_path / "fx"
    burst = [tool("read_file", path="checks.py", start_line=s, end_line=s + 199) for s in range(1, 6000, 200)]
    for n in range(1, 5):
        write_fixture(fixtures, "builder", n, {"tool_calls": burst})
    write_fixture(fixtures, "builder", 5, {"tool_calls": [FINISH]})
    job = builder_job(repo)
    job.max_steps = 5
    result = engine_for(make_client(tmp_path, fixtures)).run(job)

    assert result.status == "done"
    results = _tool_results(tmp_path)
    ran = [r for r in results if not r.startswith(("Not run", "You already"))]
    # one step's worth; a later identical call runs again only if its result was
    # trimmed (8K test context), and at most MAX_READS_OF_SAME_CALL times in all
    assert 8 <= len(ran) <= 8 * MAX_READS_OF_SAME_CALL
    assert len(results) == 4 * len(burst) + 1
