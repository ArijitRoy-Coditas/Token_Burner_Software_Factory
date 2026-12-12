"""Builder unstuck + Agent activity (SPEC §23.15): reasoning kept for people only,
no `run` tool without commands, gpt-oss tool names mapped, `.git` never listed,
and the dashboard's transcript view."""

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from factory.engines.native import _salvaged_finish
from factory.engines.prompts import render
from factory.llm.client import LLMClient, ToolCall, ToolCallRejected
from factory.models import BuilderOutput, Commands
from factory.stations.agents import _tools
from factory.stations.agents import load_prompt
from factory.tools.context import ToolContext
from factory.tools.fs import list_files
from factory.tools.registry import Registry, resolve_alias, tool_schemas, tools_for_role
from factory.tools.run import runnable_names

from llm_helpers import MAIN_KEY, Router, make_client as http_client, make_config, ok
from tests.test_dashboard import setup, ui_source  # noqa: F401 - pytest fixture
from tests.test_native_engine import builder_job, engine_for, make_client, tool, write_fixture

RUN_ID = "20261212-143005-pricing-a3f9"


def _transcript(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "transcript.jsonl").read_text().splitlines()]


# --- reasoning: in the transcript, never in the history ----------------------------------


def test_http_reasoning_is_kept_apart_from_the_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    router = Router(main_test=[ok(content="hi", reasoning="let me think about it")])
    with http_client(make_config(tmp_path), router) as client:
        resp = client.chat("strong", [{"role": "user", "content": "x"}], None, "native", "builder", None)
    assert resp.reasoning == "let me think about it"
    assert "reasoning" not in resp.message and resp.message["content"] == "hi"


def test_reasoning_and_model_go_to_the_transcript_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"reasoning": "I should list files first",
                                           "tool_calls": [tool("list_files")]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    client = make_client(tmp_path, fixtures)
    sent: list[list[dict]] = []
    real = client.chat

    def spy(model, messages, *args, **kwargs):  # noqa: ANN001, ANN202
        sent.append(json.loads(json.dumps(messages)))
        return real(model, messages, *args, **kwargs)

    client.chat = spy  # type: ignore[method-assign]
    assert engine_for(client).run(builder_job(repo)).status == "done"
    first = [r for r in _transcript(tmp_path) if r["role"] == "assistant"][0]
    assert first["reasoning"] == "I should list files first" and first["model"] == "m" and first["ts"]
    assert all("reasoning" not in m and "model" not in m and "ts" not in m for m in sent[1])


# --- no run tool without commands ----------------------------------------------------------


def test_runnable_names_are_only_commands_that_are_set() -> None:
    assert runnable_names(None, "build") == set()
    assert runnable_names(Commands(runner="generic"), "build") == set()
    commands = Commands(runner="pytest", build="make", test="pytest", test_single="pytest {path}")
    assert runnable_names(commands, None) == {"build", "test_single"}
    assert runnable_names(commands, "test") == {"build", "test", "test_single"}


def test_builder_has_no_run_tool_when_nothing_can_run() -> None:
    assert "run" not in _tools("builder", Commands(runner="generic"), "build")
    assert "run" in _tools("builder", Commands(runner="generic", build="make"), None)


@pytest.mark.parametrize("runnable, expect", [("", "no run tool"), ("build, lint", "you can run with run: build, lint")])
def test_builder_prompt_says_what_can_run(runnable: str, expect: str) -> None:
    text = render(load_prompt("builder"), {"task": "t", "spec_excerpt": "s", "repo_map": "r", "feedback": "",
                                           "runnable": runnable, "new_project": False})
    assert expect in text.replace("Commands you can run", "you can run")


# --- .git never listed -----------------------------------------------------------------------


def test_worktree_git_file_is_not_listed(tmp_path: Path) -> None:
    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")  # how a worktree looks
    ctx = ToolContext(job=builder_job(repo), env={})
    assert list_files(ctx, {}) == "(empty: no files here yet)"


# --- gpt-oss tool names ------------------------------------------------------------------------


@pytest.mark.parametrize("name, args, expect", [
    ("repo_browser.list_files", {"path": ""}, ("list_files", {"path": ""})),
    ("repo_browser.print_tree", {"depth": 2}, ("list_files", {"depth": 2})),
    ("repo_browser.open_file", {"path": "a.py", "line_start": 1, "line_end": 9},
     ("read_file", {"path": "a.py", "start_line": 1, "end_line": 9})),
    ("repo_browser.search", {"query": "def", "path": ""}, ("search", {"pattern": "def", "path": ""})),
    ("functions.read_file", {"path": "a.py"}, ("read_file", {"path": "a.py"})),
    ("functions.finish", {"status": "done"}, ("finish", {"status": "done"})),
    ("repo_browser.rm_rf", {}, None),
    ("shell", {"cmd": "ls"}, None),
])
def test_resolve_alias(name: str, args: dict, expect: Any) -> None:
    assert resolve_alias(name, args) == expect


def test_foreign_name_runs_as_our_tool_with_a_note(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    ctx = ToolContext(job=builder_job(repo), env={})
    outcome = Registry().execute(ToolCall("c1", "repo_browser.print_tree", '{"depth": 2}'), ctx)
    assert not outcome.denied
    assert outcome.content.startswith("(there is no tool 'repo_browser.print_tree'; this ran as 'list_files'")
    assert "app.py" in outcome.content
    denied = Registry().execute(ToolCall("c2", "repo_browser.rm_rf", "{}"), ctx)
    assert denied.denied


def test_aliased_tool_still_obeys_the_role_matrix(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    job = dataclasses.replace(builder_job(repo), role="analyst", tools=tools_for_role("analyst"))
    outcome = Registry().execute(ToolCall("c1", "repo_browser.write_file", '{"path": "a.py", "content": "x"}'),
                                 ToolContext(job=job, env={}))
    assert outcome.denied and not (repo / "a.py").exists()


def test_rejected_foreign_name_is_rebuilt_from_failed_generation() -> None:
    schemas = tool_schemas(tools_for_role("builder"), BuilderOutput)
    detail = ("Tool call validation failed: attempted to call tool 'repo_browser.print_tree' "
              "which was not in request.tools")
    call = _salvaged_finish(ToolCallRejected("m", detail, '{"path": "", "depth": 2}'), schemas, BuilderOutput, 3)
    assert call is not None and call.name == "repo_browser.print_tree" and json.loads(call.arguments)["depth"] == 2


# --- dashboard: Agent activity ------------------------------------------------------------------


def _write_transcript(store, name: str, records: list[dict]) -> Path:  # noqa: ANN001
    path = Path(store.transcripts_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_transcripts_listed_and_read_in_pages(setup) -> None:  # noqa: F811
    _, client, store, _ = setup
    _write_transcript(store, "analyst-analyst-1.jsonl", [{"role": "system", "content": "s"}])
    path = _write_transcript(store, "builder-T1-2.jsonl", [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "model": "m", "reasoning": "hmm",
         "tool_calls": [{"id": "1", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]}])
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"role": "tool", "con')  # half-written line: not returned yet
    rows = client.get("/api/transcripts").json()
    assert {(r["role"], r["ident"], r["n"]) for r in rows} == {("analyst", "analyst", 1), ("builder", "T1", 2)}
    page = client.get("/api/transcript", params={"name": "builder-T1-2.jsonl"}).json()
    assert [r["role"] for r in page["records"]] == ["user", "assistant"] and page["next"] == 2
    assert page["records"][1]["reasoning"] == "hmm"
    assert client.get("/api/transcript", params={"name": "builder-T1-2.jsonl", "after": 2}).json()["records"] == []


@pytest.mark.parametrize("name", ["../state.json", "x.jsonl", "builder-T1-9.jsonl", "builder-../../a-1.jsonl",
                                  ".hidden-x-1.jsonl"])
def test_transcript_names_are_checked(setup, name: str) -> None:  # noqa: F811
    _, client, _, _ = setup
    assert client.get("/api/transcript", params={"name": name}).status_code == 404


def test_page_has_agent_activity() -> None:
    src = ui_source("views/AgentActivity.tsx")
    assert '"/api/transcripts"' in src and '"/api/transcript"' in src and "thinking" in src
    assert "<AgentActivity run={run} live={state.live} />" in ui_source("views/LiveView.tsx")
