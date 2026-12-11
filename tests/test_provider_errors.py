"""First real run fixes (SPEC §23.9): provider rejections are not outages, rejected
tool calls are retried (with the real tool names after a made-up one), schemas carry no server-enforced limits, repeated tool
calls are cut short, and an empty repo skips the Mapper model."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from factory.engines.native import MAX_REJECTED_IN_A_ROW, MAX_REPEATS, REPEAT_MESSAGE, _signature
from factory.events import EventWriter, read_events
from factory.llm.client import LLMClient, ModelCallFailed, ToolCall, ToolCallRejected
from factory.models import ROLE_OUTPUT_MODELS, Commands, check_repo_map_headings
from factory.orchestrator import Orchestrator
from factory.runstore import RunStore
from factory.stations import mapper as mapper_station
from factory.tools.context import ToolContext
from factory.tools.fs import list_files, read_file
from factory.tools.registry import ROLE_TOOLS, relax_schema, tool_schemas

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.gitfix import init_repo
from tests.test_native_engine import builder_job, engine_for, make_client, tool, write_fixture

GROQ_DETAIL = ("Tool call validation failed: parameters for tool list_files did not match schema: "
               "errors: [`/depth`: maximum: got 5, want 3]")


def _raise_first(client: LLMClient, *errors: Exception) -> list[int]:
    """The first chat() calls raise ``errors`` in order (before the fake answers)."""
    real, left, calls = client.chat, list(errors), [0]

    def chat(*args: Any, **kwargs: Any):
        calls[0] += 1
        if left:
            raise left.pop(0)
        return real(*args, **kwargs)

    client.chat = chat  # type: ignore[method-assign]
    return calls


def _transcript(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "transcript.jsonl").read_text().splitlines()]


# --- 1/2. rejected requests and rejected tool calls in the agent loop ----------------


def test_rejected_tool_call_is_retried_once_with_the_providers_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    client = make_client(tmp_path, fixtures)
    _raise_first(client, ToolCallRejected("m", GROQ_DETAIL))
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "done"
    assert result.steps == 2  # the rejected call counts as a normal step
    notes = [m for m in _transcript(tmp_path) if m.get("role") == "user" and "rejected" in (m.get("content") or "")]
    assert len(notes) == 1 and "maximum: got 5, want 3" in notes[0]["content"]


def test_rejected_three_times_in_a_row_ends_the_job(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    client = make_client(tmp_path, tmp_path / "fx")
    _raise_first(client, *[ToolCallRejected("m", GROQ_DETAIL) for _ in range(MAX_REJECTED_IN_A_ROW)])
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "error" and result.steps == MAX_REJECTED_IN_A_ROW
    assert f"rejected the model's tool call {MAX_REJECTED_IN_A_ROW} times in a row" in (result.error or "")
    assert "got 5, want 3" in (result.error or "")


def test_made_up_tool_name_gets_the_real_tool_names(tmp_path: Path) -> None:
    """gpt-oss on Groq leaks channel names as tools ('commentary', 'json')."""
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    client = make_client(tmp_path, fixtures)
    detail = ("Tool call validation failed: tool call validation failed: "
              "attempted to call tool '{}' which was not in request.tools")
    _raise_first(client, ToolCallRejected("m", detail.format("commentary")),
                 ToolCallRejected("m", detail.format("json")))
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "done" and result.steps == 3
    notes = [m["content"] for m in _transcript(tmp_path)
             if m.get("role") == "user" and "rejected" in (m.get("content") or "")]
    assert len(notes) == 2
    assert "no tool named 'commentary'" in notes[0] and "no tool named 'json'" in notes[1]
    assert "read_file" in notes[1] and "finish" in notes[1]


def test_other_rejected_request_ends_the_job_without_escalating(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    client = make_client(tmp_path, tmp_path / "fx")
    _raise_first(client, ModelCallFailed("m", "HTTP 400 bad request"))
    result = engine_for(client).run(builder_job(repo))  # does not raise ModelUnavailable
    assert result.status == "error" and "HTTP 400" in (result.error or "")


def test_a_400_in_the_mapper_fails_the_run_and_never_asks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    config = make_config(tmp_path)
    with LLMClient(config) as client:
        _raise_first(client, ModelCallFailed("m", "HTTP 400 Tool call validation failed elsewhere"))
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "t.md"),
                                  repo_source=source, skip_doctor=True)
        orch.sleep = lambda s: pytest.fail("must not wait for an outage")
        assert orch.run() == "failed"
    store = orch.store
    assert not Path(store.questions_jsonl).exists()
    assert "question" not in [e.type for e in read_events(store.events_jsonl)]
    assert "mapper failed" in (store.load_state().stuck_on or "")


# --- 3. schemas without server-enforced limits; code clamps ---------------------------


LIMIT_KEYS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "enum", "const", "minLength",
              "maxLength", "minItems", "maxItems", "pattern", "format", "uniqueItems", "multipleOf"}


def _limits(schema: Any, found: set[str]) -> set[str]:
    """Schema keywords that are limits (property *names* like search's ``pattern`` are not)."""
    if isinstance(schema, list):
        for item in schema:
            _limits(item, found)
    elif isinstance(schema, dict):
        for key, value in schema.items():
            if key in LIMIT_KEYS or (key == "additionalProperties" and value is False):
                found.add(key)
            if key in ("properties", "$defs", "definitions") and isinstance(value, dict):
                for sub in value.values():
                    _limits(sub, found)
            else:
                _limits(value, found)
    return found


@pytest.mark.parametrize("role", sorted(ROLE_OUTPUT_MODELS))
def test_sent_schemas_have_no_server_enforced_limits(role: str) -> None:
    tools = list(ROLE_TOOLS.get(role, ROLE_TOOLS["mapper"]))
    assert _limits(tool_schemas(tools, ROLE_OUTPUT_MODELS[role]), set()) == set()


def test_limits_move_into_the_description() -> None:
    relaxed = relax_schema({"type": "object", "additionalProperties": False, "properties": {
        "depth": {"type": "integer", "minimum": 1, "maximum": 3, "description": "tree depth"},
        "status": {"enum": ["done", "blocked"]},
        "tags": {"type": "array", "items": {"type": "string", "maxLength": 20}, "maxItems": 5}}})
    props = relaxed["properties"]
    assert props["depth"] == {"type": "integer", "description": "tree depth (min 1; max 3)"}
    assert props["status"] == {"description": 'one of: "done", "blocked"'}
    assert props["tags"] == {"type": "array", "items": {"type": "string", "description": "max length 20"},
                             "description": "max items 5"}
    assert "additionalProperties" not in relaxed


def _ctx(repo: Path) -> ToolContext:
    from factory.engines.base import AgentJob

    job = AgentJob(role="mapper", run_id="r", task_id=None, model="m", system_prompt="", user_prompt="",
                   workdir=repo, write_base=None, tools=["list_files", "read_file"], max_steps=5,
                   output_model=None, output_path=None)
    return ToolContext(job=job, env={})


def test_list_files_clamps_depth_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "a" / "b" / "c" / "d").mkdir(parents=True)
    out = list_files(_ctx(tmp_path), {"depth": 5})
    assert out.splitlines()[0] == "(depth clamped to 3)"
    assert "c/" in out and "d/" not in out
    assert not list_files(_ctx(tmp_path), {"depth": 2}).startswith("(depth")


def test_read_file_clamps_start_line_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("one\ntwo\n")
    out = read_file(_ctx(tmp_path), {"path": "f.txt", "start_line": 0})
    assert out.startswith("(start_line clamped to 1)\nf.txt (lines 1-2 of 2)")


# --- 4. repeated tool calls --------------------------------------------------------------


def _call(name: str, **args: Any) -> ToolCall:
    return ToolCall("c", name, json.dumps(args))


def test_signature_normalises_paths_and_key_order() -> None:
    assert _signature(_call("list_files")) == _signature(_call("list_files", path="./"))
    assert _signature(_call("read_file", path="./src/a.py", start_line=1)) == \
        _signature(ToolCall("c", "read_file", '{"start_line": 1, "path": "src//a.py "}'))
    assert _signature(_call("list_files", depth=1)) != _signature(_call("list_files", depth=2))
    assert _signature(ToolCall("c", "x", "not json")) is None


def _tool_results(tmp_path: Path) -> list[str]:
    return [m["content"] for m in _transcript(tmp_path) if m.get("role") == "tool"]


def test_identical_call_is_not_run_again(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n")
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("read_file", path="a.py")]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("read_file", path="./a.py")]})
    write_fixture(fixtures, "builder", 3, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    calls: list[str] = []
    engine = engine_for(make_client(tmp_path, fixtures))
    real = engine.registry.execute
    engine.registry.execute = lambda call, ctx: (calls.append(call.name), real(call, ctx))[1]  # type: ignore[method-assign]
    result = engine.run(builder_job(repo))
    assert result.status == "done"
    assert calls == ["read_file", "finish"]  # the repeat never reached the tool
    assert _tool_results(tmp_path)[1] == REPEAT_MESSAGE


def test_identical_result_is_flagged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()  # empty: every listing is "(empty)"
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("list_files", depth=1)]})
    write_fixture(fixtures, "builder", 2, {"tool_calls": [tool("list_files", depth=3)]})
    write_fixture(fixtures, "builder", 3, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))
    assert result.status == "done"
    assert _tool_results(tmp_path)[:2] == ["(empty: no files here yet)", REPEAT_MESSAGE]


def test_different_edits_with_the_same_kind_of_result_are_not_repeats(tmp_path: Path) -> None:
    """Live run 20261212-010915: five different successful edit_file calls all answered
    "edited app.py (1 replacement)"; the 2nd-5th were called repeats and the job ended
    before the Builder could finish (§23.36)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n")
    fixtures = tmp_path / "fx"
    for n, name in enumerate("abcde", start=1):
        write_fixture(fixtures, "builder", n, {"tool_calls": [
            tool("edit_file", path="app.py", search=f"{name} = {n}", replace=f"{name} = {n * 10}")]})
    write_fixture(fixtures, "builder", 6, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))
    assert result.status == "done", result.error
    assert REPEAT_MESSAGE not in _tool_results(tmp_path)
    assert (repo / "app.py").read_text() == "a = 10\nb = 20\nc = 30\nd = 40\ne = 50\n"
    assert _tool_results(tmp_path)[2] == "edited app.py (1 replacement, now line 3)"


def test_fourth_repeat_ends_the_job(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    variants = [{}, {"path": "."}, {"path": "./"}, {"depth": 2}, {"path": "", "depth": 2}]
    for n, args in enumerate(variants, start=1):  # the empty-repo mapper pattern from the real run
        write_fixture(fixtures, "builder", n, {"tool_calls": [tool("list_files", **args)]})
    result = engine_for(make_client(tmp_path, fixtures)).run(builder_job(repo))
    assert result.status == "error" and f"{MAX_REPEATS} times" in (result.error or "")
    assert result.steps == 1 + MAX_REPEATS


# --- 5. empty repo skips the Mapper model ---------------------------------------------


@pytest.mark.parametrize("files, empty", [
    ([], True), (["README.md"], True), (["readme", ".gitignore"], True), (["README.rst", ".gitignore"], True),
    (["README.md", "main.py"], False), (["docs/README.md"], False), ([".github/workflows/ci.yml"], False),
])
def test_is_empty_project(files: list[str], empty: bool) -> None:
    assert mapper_station.is_empty_project(files) is empty


class _NoModel:
    def chat(self, *a: Any, **k: Any) -> None:
        raise AssertionError("the Mapper model must not be called for an empty project")


def test_empty_repo_writes_the_map_without_the_model(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo, {"README.md": "# New thing\n", ".gitignore": "node_modules\n"})
    store = RunStore.create(tmp_path / "home", "empty")
    events = EventWriter(store.events_jsonl, store.run_id)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    outcome = mapper_station.run_mapper(_NoModel(), store, make_config(tmp_path), repo=repo, env=env,
                                        events=events)  # type: ignore[arg-type]
    assert outcome.ok and outcome.result.tokens_in == 0 and outcome.result.steps == 0
    text = Path(store.repo_map_md).read_text(encoding="utf-8")
    assert check_repo_map_headings(text) == []
    assert "Empty project" in text and "README.md" in text
    commands = Commands.model_validate_json(Path(store.commands_json).read_text(encoding="utf-8"))
    assert commands.runner == "generic"
    assert [e.type for e in read_events(store.events_jsonl)] == ["decision"]


def test_initial_commit_only_repo_is_empty(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                    "-m", "Initial commit"], cwd=repo, check=True)
    assert mapper_station.tracked_files(repo, {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}) == []
