"""Model agnostic tool calling (SPEC §8.2): json tool mode, text tool calls in native
replies, automatic switch when a server does not take ``tools``, <think> stripping."""

import json
from pathlib import Path

import pytest

from factory.llm.client import ToolCallRejected
from factory.llm.tool_text import parse_tool_call, resolve_tool_name, salvage_tool_call, strip_think, to_text_messages
from llm_helpers import Router, make_client, make_config, ok, status

NAMES = {"read_file", "finish"}
TOOLS = [{"type": "function", "function": {"name": n, "description": f"{n} tool",
                                           "parameters": {"type": "object"}}} for n in sorted(NAMES)]
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}]


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", "main-key-value-1234567890")
    monkeypatch.setenv("TEST_SECOND_KEY", "second-key-value-0987654321")


# --- parser -----------------------------------------------------------------


@pytest.mark.parametrize("text", [
    '```json\n{"tool": "read_file", "args": {"path": "a.py"}}\n```',
    'I will read it.\n{"name": "read_file", "arguments": {"path": "a.py"}}',
    '{"tool": "read_file", "args": {"path": "a.py",},}',  # trailing commas
    '<tool_call>{"name": "read_file", "arguments": "{\\"path\\": \\"a.py\\"}"}</tool_call>',  # args as a string
    '{"tool": "read_file", "args": {"path": "a.py", "note": "a } inside a string"}}',
])
def test_parses_common_tool_call_shapes(text: str) -> None:
    call, error = parse_tool_call(text, NAMES)
    assert error is None and call is not None
    assert call["function"]["name"] == "read_file"
    assert json.loads(call["function"]["arguments"])["path"] == "a.py"


def test_unknown_tool_and_no_call_say_what_to_fix() -> None:
    call, error = parse_tool_call('{"tool": "rm_rf", "args": {}}', NAMES)
    assert call is None and "no tool 'rm_rf'" in error and "read_file" in error
    call, error = parse_tool_call("Let me think about it.", NAMES)
    assert call is None and '"tool"' in error


def test_strip_think() -> None:
    assert strip_think("<think>plan {\"tool\": 1}</think>\nanswer") == "answer"
    assert strip_think("<think>cut off before the end") == ""
    assert strip_think("plain") == "plain" and strip_think(None) is None


def test_history_becomes_alternating_text() -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}
    history = [*MESSAGES, {"role": "assistant", "content": None, "tool_calls": [call]},
               {"role": "tool", "tool_call_id": "c1", "content": "x = 1"},
               {"role": "user", "content": "You did not call a tool."}]
    out = to_text_messages(history, TOOLS)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "user"]
    assert "read_file tool" in out[0]["content"] and '"tool": "read_file"' in out[2]["content"]
    assert out[3]["content"].startswith("Result of read_file:\nx = 1") and "did not call" in out[3]["content"]
    assert all("tool_calls" not in m for m in out)


# --- client -----------------------------------------------------------------


def _config(tmp_path: Path, tool_mode: str = "native"):
    return make_config(tmp_path, models={
        "strong": {"provider": "main", "id": "vendor/large", "context": 8000, "tool_mode": tool_mode}},
        default={"model": "strong"})


def _chat(client):
    return client.chat("strong", list(MESSAGES), TOOLS, "native", "builder", None)


def test_json_mode_sends_no_tools_and_reads_the_call_from_text(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content='```json\n{"tool": "read_file", "args": {"path": "a.py"}}\n```')])
    with make_client(_config(tmp_path, "json"), router) as client:
        resp = _chat(client)
    body = router.bodies()[0]
    assert "tools" not in body and "read_file tool" in body["messages"][0]["content"]
    assert [c.name for c in resp.tool_calls] == ["read_file"] and resp.message["content"] is None


def test_json_mode_reply_without_a_call_carries_the_fix(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content="I think we should read a.py")])
    with make_client(_config(tmp_path, "json"), router) as client:
        resp = _chat(client)
    assert not resp.tool_calls and resp.tool_error and '"tool"' in resp.tool_error


def test_native_reply_with_the_call_in_content_is_used(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content='<think>hmm</think>{"name": "finish", "arguments": {"status": "done"}}')])
    with make_client(_config(tmp_path), router) as client:
        resp = _chat(client)
    assert "tools" in router.bodies()[0]
    assert [c.name for c in resp.tool_calls] == ["finish"] and resp.tool_error is None


def test_server_without_tool_support_switches_to_json_mode(tmp_path: Path) -> None:
    rejected = status(400, text='{"error": {"message": "registry.ollama.ai/library/gemma does not support tools"}}')
    router = Router(main_test=[rejected, ok(content='{"tool": "read_file", "args": {"path": "a.py"}}'),
                               ok(content='{"tool": "finish", "args": {}}')])
    with make_client(_config(tmp_path), router) as client:
        first = _chat(client)
        assert client.tool_mode("strong") == "json"
        _chat(client)  # remembered: no second rejection
    tools_sent = ["tools" in b for b in router.bodies()]
    assert tools_sent == [True, False, False]
    assert [c.name for c in first.tool_calls] == ["read_file"]


def test_vllm_without_tool_parser_is_detected(tmp_path: Path) -> None:
    rejected = status(400, text='{"message": "\\"auto\\" tool choice requires --enable-auto-tool-choice '
                                'and --tool-call-parser to be set"}')
    router = Router(main_test=[rejected, ok(content='{"tool": "finish", "args": {}}')])
    with make_client(_config(tmp_path), router) as client:
        resp = _chat(client)
    assert [c.name for c in resp.tool_calls] == ["finish"]


# --- trained-in tool names (aliases) ----------------------------------------


@pytest.mark.parametrize("name,expected", [
    ("read_file", "read_file"), ("json", "finish"), ("functions.read_file", "read_file"),
    ("repo_browser.open_file", "read_file"), ("FINAL_ANSWER", "finish"),
    ("grep", None),  # search is not offered: never aliased to a tool the role lacks
    ("rm_rf", None),
])
def test_resolve_tool_name(name: str, expected: str | None) -> None:
    assert resolve_tool_name(name, NAMES) == expected


def test_llama_function_tag_and_alias_are_parsed() -> None:
    call, error = parse_tool_call('<function=json>{"status": "done"}</function>', NAMES)
    assert error is None and call["function"]["name"] == "finish"
    assert json.loads(call["function"]["arguments"]) == {"status": "done"}


def test_salvage_only_when_the_name_was_the_problem() -> None:
    assert salvage_tool_call('{"name": "json", "arguments": {"a": 1}}', NAMES)["function"]["name"] == "finish"
    assert salvage_tool_call('{"name": "read_file", "arguments": {"depth": 9}}', NAMES) is None  # bad args
    assert salvage_tool_call('{"name": "rm_rf", "arguments": {}}', NAMES) is None
    assert salvage_tool_call("", NAMES) is None


def _groq_rejection(name: str, generation: str):
    return status(400, text=json.dumps({"error": {
        "message": f"Tool call validation failed: attempted to call tool '{name}' which was not in request.tools",
        "type": "invalid_request_error", "code": "tool_use_failed", "failed_generation": generation}}))


def test_groq_rejected_trained_in_name_is_used_as_the_offered_tool(tmp_path: Path) -> None:
    router = Router(main_test=[_groq_rejection("json", '{"name": "json", "arguments": {"status": "done"}}')])
    with make_client(_config(tmp_path), router) as client:
        resp = _chat(client)
    assert [c.name for c in resp.tool_calls] == ["finish"] and json.loads(resp.tool_calls[0].arguments) == {
        "status": "done"}
    assert client.tool_mode("strong") == "native" and len(router.requests) == 1


def test_native_call_with_trained_in_name_is_renamed(tmp_path: Path) -> None:
    call = {"id": "c1", "type": "function", "function": {"name": "functions.read_file", "arguments": "{}"}}
    router = Router(main_test=[ok(content=None, tool_calls=[call])])
    with make_client(_config(tmp_path), router) as client:
        resp = _chat(client)
    assert [c.name for c in resp.tool_calls] == ["read_file"]


def test_second_rejection_switches_the_model_to_json_mode(tmp_path: Path) -> None:
    unknown = _groq_rejection("python", '{"name": "python", "arguments": {"code": "1"}}')
    router = Router(main_test=[unknown, unknown, ok(content='{"tool": "finish", "args": {}}')])
    with make_client(_config(tmp_path), router) as client:
        with pytest.raises(ToolCallRejected):
            _chat(client)  # first: the agent loop tells the model
        resp = _chat(client)  # second: provider stops validating, call read from text
    assert client.tool_mode("strong") == "json"
    assert ["tools" in b for b in router.bodies()] == [True, True, False]
    assert [c.name for c in resp.tool_calls] == ["finish"]
