"""Model client: §9.1 request/accounting and the §9.2 retry/fallback table (httpx mocked)."""

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from factory.events import read_events
from factory.llm.cache import ResponseCache
from factory.llm.client import (
    EMPTY_REMINDER,
    MIN_MAX_TOKENS,
    PROMPT_ESTIMATE_MARGIN,
    ContextTooLargeForProvider,
    RETRY_AFTER_MAX_S,
    ModelCallFailed,
    ModelUnavailable,
    ToolCallRejected,
    parse_retry_after,
    trim_tool_results,
)
from factory.runstore import RunStore
from llm_helpers import MAIN_KEY, SECOND_KEY, Router, completion, make_client, make_config, ok, status

RUN_ID = "20261212-143005-pricing-a3f9"
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}]


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_MAIN_KEY", MAIN_KEY)
    monkeypatch.setenv("TEST_SECOND_KEY", SECOND_KEY)


def _chat(client, role: str = "builder", run_id: str | None = RUN_ID, messages=None, tools=None, model="strong"):
    return client.chat(model, list(messages or MESSAGES), tools, "native", role, run_id, task="T1", station="build")


def _events(tmp_path: Path, type_: str | None = None):
    events = read_events(RunStore(tmp_path / "home", RUN_ID).events_jsonl)
    return [e for e in events if type_ is None or e.type == type_]


# --- §9.1 request and accounting -------------------------------------------


def test_request_shape_and_auth_header(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    tools = [{"type": "function", "function": {"name": "finish", "parameters": {"type": "object"}}}]
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client, tools=tools)
    request = router.requests[0]
    assert str(request.url) == "https://main.test/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {MAIN_KEY}"
    body = router.bodies()[0]
    assert body["model"] == "vendor/large"
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 4096
    assert body["tools"] == tools
    assert response.content == "hello" and response.model == "strong"


@pytest.mark.parametrize("role,temperature", [("analyst", 0.4), ("tester", 0.4), ("mapper", 0.2), ("reviewer", 0.2)])
def test_temperature_by_role(tmp_path: Path, role: str, temperature: float) -> None:
    router = Router(main_test=[ok()])
    with make_client(make_config(tmp_path), router) as client:
        _chat(client, role=role)
    assert router.bodies()[0]["temperature"] == temperature


def test_max_tokens_from_model_config(tmp_path: Path) -> None:
    router = Router(second_test=[ok()])
    with make_client(make_config(tmp_path), router) as client:
        _chat(client, model="other")
    assert router.bodies()[0]["max_tokens"] == 1000
    assert str(router.requests[0].url) == "https://second.test/v1/chat/completions"


def test_tool_calls_are_parsed(tmp_path: Path) -> None:
    calls = [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}},
             {"id": "c2", "type": "function", "function": {"name": "finish", "arguments": {"status": "done"}}}]
    router = Router(main_test=[ok(content=None, tool_calls=calls)])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert [(c.id, c.name) for c in response.tool_calls] == [("c1", "read_file"), ("c2", "finish")]
    assert json.loads(response.tool_calls[1].arguments) == {"status": "done"}
    assert response.message["tool_calls"][1]["function"]["arguments"] == '{"status": "done"}'
    assert not response.empty


def test_tokens_and_cost_from_usage(tmp_path: Path) -> None:
    router = Router(main_test=[ok(usage={"prompt_tokens": 1000, "completion_tokens": 200})])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert (response.tokens_in, response.tokens_out, response.estimated) == (1000, 200, False)
    assert response.cost_usd == pytest.approx((1000 * 2.0 + 200 * 10.0) / 1_000_000)
    [event] = _events(tmp_path, "model_call")
    assert (event.tokens_in, event.tokens_out, event.model, event.task, event.role) == (1000, 200, "strong", "T1", "builder")
    assert event.detail["estimated"] is False


def test_tokens_estimated_when_usage_missing(tmp_path: Path) -> None:
    messages = [{"role": "system", "content": "s" * 40}, {"role": "user", "content": "u" * 41}]
    router = Router(main_test=[ok(content="x" * 10)])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client, messages=messages)
    assert response.estimated is True
    assert response.tokens_in == math.ceil(81 / 4)
    assert response.tokens_out == math.ceil(10 / 4)
    assert response.cost_usd == pytest.approx((21 * 2.0 + 3 * 10.0) / 1_000_000)
    [event] = _events(tmp_path, "model_call")
    assert event.detail["estimated"] is True and event.tokens_in == 21


def test_partial_usage_estimates_the_missing_part(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content="abcd", usage={"prompt_tokens": 77})])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert (response.tokens_in, response.tokens_out, response.estimated) == (77, 1, True)


def test_json_mode_is_an_extension_point(tmp_path: Path) -> None:
    with make_client(make_config(tmp_path), Router(main_test=[ok()])) as client:
        with pytest.raises(NotImplementedError):
            client.chat("strong", MESSAGES, None, "json", "builder", None)


def test_no_events_without_run_id(tmp_path: Path) -> None:
    with make_client(make_config(tmp_path), Router(main_test=[ok()])) as client:
        _chat(client, run_id=None)
    assert not (tmp_path / "home" / "runs").exists()


def test_key_never_written_to_events(tmp_path: Path) -> None:
    router = Router(main_test=[status(500, text=f"echo {MAIN_KEY}"), ok()])
    with make_client(make_config(tmp_path), router, sleeps=[]) as client:
        _chat(client)
    text = RunStore(tmp_path / "home", RUN_ID).events_jsonl.read_text()
    assert MAIN_KEY not in text and "[REDACTED]" in text


# --- §9.2 HTTP 429 ---------------------------------------------------------


def test_429_honours_retry_after(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(429, {"Retry-After": "7"}), ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = _chat(client)
    assert response.content == "hello"
    assert sleeps == [7.0]
    [retry] = _events(tmp_path, "retry")
    assert retry.detail["reason"] == "rate_limit" and retry.detail["wait_s"] == 7.0
    assert retry.model == "strong"


def test_429_retry_after_is_capped(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(429, {"Retry-After": "86400"}), ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        _chat(client)
    assert sleeps == [RETRY_AFTER_MAX_S]


def test_429_without_retry_after_backs_off_with_jitter(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(429), status(429), ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        _chat(client)
    assert len(sleeps) == 2
    for wait, base in zip(sleeps, (2, 4)):
        assert base <= wait < base + 1
    assert len(_events(tmp_path, "retry")) == 2


def test_429_exhaustion_falls_back_after_five_retries(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(429)], second_test=[ok(content="from other")])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = _chat(client)
    assert router.hosts() == ["main.test"] * 6 + ["second.test"]
    assert [math.floor(s) for s in sleeps] == [2, 4, 8, 16, 32]
    assert response.model == "other" and response.content == "from other"
    [fallback] = _events(tmp_path, "fallback")
    assert fallback.detail["from"] == "strong" and fallback.detail["to"] == "other"
    assert "429" in fallback.detail["reason"]
    assert len(_events(tmp_path, "retry")) == 5


def test_rate_limit_error_in_http_200_body_is_retried(tmp_path: Path) -> None:
    sleeps: list[float] = []
    gateway_error = httpx.Response(200, json={"error": {"code": 429, "message": "slow down"}})
    router = Router(main_test=[gateway_error, ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        assert _chat(client).content == "hello"
    assert len(sleeps) == 1


# --- §9.2 HTTP 5xx, timeouts, connection errors -----------------------------


def test_5xx_then_success(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(503), ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = _chat(client)
    assert response.content == "hello" and response.model == "strong"
    assert len(sleeps) == 1 and 2 <= sleeps[0] < 3
    [retry] = _events(tmp_path, "retry")
    assert retry.detail["reason"] == "server" and "503" in retry.detail["error"]


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
def test_connection_errors_and_timeouts_are_retried(tmp_path: Path, error: Exception) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[error, ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        assert _chat(client).content == "hello"
    assert len(sleeps) == 1


def test_invalid_json_body_is_retried_like_5xx(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[httpx.Response(200, text="<html>bad gateway</html>"), ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        assert _chat(client).content == "hello"
    assert len(sleeps) == 1


def test_5xx_exhaustion_falls_back_after_three_retries(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(500)], second_test=[ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = _chat(client)
    assert router.hosts() == ["main.test"] * 4 + ["second.test"]
    assert [math.floor(s) for s in sleeps] == [2, 4, 8]
    assert response.model == "other"


def test_all_fallbacks_exhausted_raises_model_unavailable(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(500)], second_test=[status(502)])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        with pytest.raises(ModelUnavailable) as info:
            _chat(client)
    assert info.value.models == ["strong", "other"]
    assert len(info.value.reasons) == 2
    assert router.hosts() == ["main.test"] * 4 + ["second.test"] * 4
    assert len(_events(tmp_path, "fallback")) == 1
    assert len(_events(tmp_path, "retry")) == 6


# --- §9.2 other failures ----------------------------------------------------


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_other_4xx_never_falls_back_or_escalates(tmp_path: Path, code: int) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(code, text="bad request")], second_test=[ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        with pytest.raises(ModelCallFailed) as info:
            _chat(client)
    assert not isinstance(info.value, ModelUnavailable)
    assert f"HTTP {code}" in str(info.value)
    assert sleeps == [] and router.hosts() == ["main.test"]
    assert _events(tmp_path, "fallback") == []
    [error] = _events(tmp_path, "error")
    assert error.detail["reason"] == "model_call_failed"


def test_missing_key_is_not_an_outage_and_names_only_the_variable(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_MAIN_KEY")
    router = Router(main_test=[ok()], second_test=[ok()])
    with make_client(make_config(tmp_path), router) as client:
        with pytest.raises(ModelCallFailed) as info:
            _chat(client)
    assert "TEST_MAIN_KEY" in str(info.value) and router.requests == []


GROQ_TOOL_ERROR = json.dumps({"error": {
    "message": "Tool call validation failed: parameters for tool list_files did not match schema: "
               "errors: [`/depth`: maximum: got 5, want 3]",
    "type": "invalid_request_error", "code": "tool_use_failed",
    "failed_generation": '{"name": "list_files", "arguments": {"depth": 5}}'}})


def test_groq_tool_validation_400_is_a_rejected_tool_call(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[status(400, text=GROQ_TOOL_ERROR)], second_test=[ok()])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        with pytest.raises(ToolCallRejected) as info:
            _chat(client)
    assert "maximum: got 5, want 3" in info.value.detail
    assert info.value.detail.startswith("Tool call validation failed")
    assert info.value.failed_generation == '{"name": "list_files", "arguments": {"depth": 5}}'
    assert router.hosts() == ["main.test"] and sleeps == []  # no retry, no fallback
    [error] = _events(tmp_path, "error")
    assert error.detail["reason"] == "tool_call_rejected"


def test_tool_use_failed_in_http_200_body_is_a_rejected_tool_call(tmp_path: Path) -> None:
    body = httpx.Response(200, json={"error": {"message": "Tool call validation failed: bad", "code": "tool_use_failed"}})
    with make_client(make_config(tmp_path), Router(main_test=[body])) as client:
        with pytest.raises(ToolCallRejected):
            _chat(client)


def test_outage_then_bad_reply_is_not_all_unavailable(tmp_path: Path) -> None:
    router = Router(main_test=[status(503)], second_test=[_truncated()])
    models = {
        "strong": {"provider": "main", "id": "vendor/large", "context": 128000},
        "other": {"provider": "second", "id": "vendor2/x", "context": 1000, "max_tokens": 1000},
    }
    with make_client(make_config(tmp_path, models=models), router) as client:
        with pytest.raises(ModelCallFailed) as info:
            _chat(client)
    assert not isinstance(info.value, ModelUnavailable) and "finish_reason=length" in str(info.value)


def _history_with_tool_results(n: int) -> list[dict]:
    messages = list(MESSAGES)
    for i in range(n):
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": f'{{"path": "f{i}.py"}}'}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "x" * 1000})
    return messages


def test_context_length_400_trims_and_retries_once(tmp_path: Path) -> None:
    sleeps: list[float] = []
    too_long = status(400, text='{"error": {"message": "This model\'s maximum context length is 8192 tokens"}}')
    router = Router(main_test=[too_long, ok()])
    messages = _history_with_tool_results(5)
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = client.chat("strong", messages, None, "native", "builder", RUN_ID)
    assert response.model == "strong" and sleeps == []
    assert messages[3]["content"] == '[trimmed: read_file {"path": "f0.py"}]'
    assert messages[-1]["content"] == "x" * 1000  # the last 6 messages stay
    sent = router.bodies()[1]["messages"]
    assert sum(m["content"].startswith("[trimmed:") for m in sent if m["role"] == "tool") == 2
    [retry] = _events(tmp_path, "retry")
    assert retry.detail == {"reason": "context_length", "wait_s": 0.0, "trimmed": 2}


def test_context_length_with_nothing_to_trim_fails_without_fallback(tmp_path: Path) -> None:
    router = Router(main_test=[status(400, text="context_length_exceeded")], second_test=[ok()])
    with make_client(make_config(tmp_path), router) as client:
        with pytest.raises(ModelCallFailed) as info:
            _chat(client)
    assert "nothing left to trim" in str(info.value)
    assert router.hosts() == ["main.test"]


def test_empty_reply_is_retried_once_with_reminder(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content=""), ok(content="done")])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert response.content == "done"
    second = router.bodies()[1]["messages"]
    assert second[-1] == {"role": "user", "content": EMPTY_REMINDER}
    assert len(second) == len(MESSAGES) + 1
    [retry] = _events(tmp_path, "retry")
    assert retry.detail["reason"] == "empty_response"
    assert len(_events(tmp_path, "model_call")) == 2


def test_second_empty_reply_is_returned(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content=None, usage={"prompt_tokens": 5, "completion_tokens": 1})])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert response.empty and len(router.requests) == 2
    assert response.tokens_in == 10  # both billed attempts are counted


# --- helpers ----------------------------------------------------------------


def test_parse_retry_after() -> None:
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    later = (now + timedelta(seconds=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after("12", now) == 12.0
    assert parse_retry_after("1.5", now) == 1.5
    assert parse_retry_after(later, now) == pytest.approx(30.0)
    assert parse_retry_after("garbage", now) is None
    assert parse_retry_after(None, now) is None
    assert parse_retry_after("-3", now) == 0.0


def test_trim_tool_results_keeps_prompts_and_tail() -> None:
    messages = _history_with_tool_results(4)
    assert trim_tool_results(messages, keep_last=6) == 1
    assert messages[:2] == MESSAGES
    assert trim_tool_results(messages, keep_last=6) == 0  # already trimmed


# --- §9.3 cache -------------------------------------------------------------


def test_cache_is_off_by_default(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(make_config(tmp_path), router) as client:
        assert client.cache is None
        _chat(client)
        _chat(client)
    assert len(router.requests) == 2


def test_cache_replays_identical_prompts(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content="first"), ok(content="second")])
    config = make_config(tmp_path, cache={"enabled": True})
    with make_client(config, router) as client:
        first = _chat(client)
        again = _chat(client)
        different = _chat(client, messages=[*MESSAGES, {"role": "user", "content": "more"}])
    assert (first.content, again.content, different.content) == ("first", "first", "second")
    assert again.cached and again.tokens_in == 0
    assert len(router.requests) == 2
    assert list((tmp_path / "home" / "cache").glob("*.json"))


def test_cache_dir_override(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(make_config(tmp_path), router, cache=ResponseCache(tmp_path / "c")) as client:
        _chat(client)
        assert _chat(client).cached
    assert len(router.requests) == 1


# --- reasoning models -------------------------------------------------------


def _truncated(reasoning: str = "Let me think about this carefully...") -> httpx.Response:
    """A reasoning model that spent all of max_tokens thinking."""
    return httpx.Response(200, json=completion(content=None, finish_reason="length", reasoning=reasoning))


def test_reasoning_field_is_ignored(tmp_path: Path) -> None:
    body = completion(content="answer", reasoning="private chain of thought " * 20)
    body["choices"][0]["message"]["reasoning_content"] = "more thoughts"
    router = Router(main_test=[httpx.Response(200, json=body)])
    with make_client(make_config(tmp_path), router) as client:
        response = _chat(client)
    assert response.content == "answer"
    assert response.message == {"role": "assistant", "content": "answer"}
    assert response.tokens_out == math.ceil(len("answer") / 4)  # estimate ignores the reasoning


def test_truncated_empty_reply_retries_with_double_max_tokens(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(second_test=[_truncated(), ok(content="done")])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        response = _chat(client, model="other")  # max_tokens 1000, context 8000
    assert response.content == "done" and response.model == "other"
    assert [b["max_tokens"] for b in router.bodies()] == [1000, 2000]
    assert router.bodies()[1]["messages"] == MESSAGES  # no reminder, no reasoning sent back
    assert sleeps == []
    [retry] = _events(tmp_path, "retry")
    assert retry.detail == {"reason": "length", "wait_s": 0.0, "max_tokens": 2000, "previous_max_tokens": 1000}
    assert len(_events(tmp_path, "model_call")) == 2  # the truncated reply was billed too


def test_grown_max_tokens_is_capped_by_context(tmp_path: Path) -> None:
    router = Router(main_test=[_truncated(), ok(content="done")])
    with make_client(make_config(tmp_path), router) as client:
        _chat(client)  # strong: default 4096, context 8000
    prompt_tokens = math.ceil(len("sys" + "do it") / 4)
    assert [b["max_tokens"] for b in router.bodies()] == [4096, 8000 - prompt_tokens]


def test_truncated_twice_falls_back(tmp_path: Path) -> None:
    router = Router(second_test=[_truncated()], main_test=[ok(content="from strong")])
    config = make_config(tmp_path, default={"model": "other", "fallbacks": ["strong"]})
    with make_client(config, router) as client:
        response = _chat(client, model="other")
    assert response.model == "strong"
    assert router.hosts() == ["second.test", "second.test", "main.test"]
    [fallback] = _events(tmp_path, "fallback")
    assert "finish_reason=length" in fallback.detail["reason"]


def test_truncated_without_room_to_grow_falls_back(tmp_path: Path) -> None:
    models = {
        "strong": {"provider": "main", "id": "vendor/large", "context": 1000, "max_tokens": 1000},
        "other": {"provider": "second", "id": "vendor2/x", "context": 8000},
    }
    router = Router(main_test=[_truncated()], second_test=[ok()])
    with make_client(make_config(tmp_path, models=models), router) as client:
        assert _chat(client).model == "other"
    assert router.hosts() == ["main.test", "second.test"]
    assert _events(tmp_path, "retry") == []


def test_empty_reply_without_length_still_gets_reminder(tmp_path: Path) -> None:
    router = Router(main_test=[httpx.Response(200, json=completion(content=None, reasoning="hmm")), ok()])
    with make_client(make_config(tmp_path), router) as client:
        _chat(client)
    assert router.bodies()[1]["messages"][-1] == {"role": "user", "content": EMPTY_REMINDER}
    assert router.bodies()[1]["max_tokens"] == 4096


# --- ping (doctor) ----------------------------------------------------------


def test_ping_ok_and_failure_does_not_retry(tmp_path: Path) -> None:
    sleeps: list[float] = []
    router = Router(main_test=[ok(content="OK")], second_test=[status(503)])
    with make_client(make_config(tmp_path), router, sleeps) as client:
        good = client.ping("strong")
        bad = client.ping("other")
    assert good.ok and "OK" in good.detail
    assert not bad.ok and "503" in bad.detail
    assert sleeps == [] and router.hosts() == ["main.test", "second.test"]
    body = router.bodies()[0]
    assert body["max_tokens"] == 256
    assert body["messages"] == [{"role": "user", "content": "Reply with the word OK"}]


@pytest.mark.parametrize("content,passes", [
    ("OK", True), ("Ok.", True), ("ok", True), ("Sure — OK!", True),
    ("hello", False), ("token", False), ("", False), (None, False),
])
def test_ping_passes_only_if_reply_contains_ok(tmp_path: Path, content: str | None, passes: bool) -> None:
    router = Router(main_test=[ok(content=content)])
    with make_client(make_config(tmp_path), router) as client:
        result = client.ping("strong")
    assert result.ok is passes
    if not passes:
        assert ("does not contain OK" in result.detail) or ("empty reply" in result.detail)


def test_ping_reasoning_model_gets_one_doubled_retry(tmp_path: Path) -> None:
    router = Router(main_test=[_truncated(), ok(content="OK", reasoning="The user wants OK.")])
    with make_client(make_config(tmp_path), router) as client:
        result = client.ping("strong")
    assert result.ok
    assert [b["max_tokens"] for b in router.bodies()] == [256, 512]


def test_ping_reasoning_model_still_truncated_fails(tmp_path: Path) -> None:
    router = Router(main_test=[_truncated()])
    with make_client(make_config(tmp_path), router) as client:
        result = client.ping("strong")
    assert not result.ok
    assert "finish_reason=length at max_tokens 512" in result.detail
    assert len(router.requests) == 2


# --- tokens_per_minute (§9.1) ------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _tpm_client(tmp_path: Path, router: Router, clock: _Clock, tpm: int):
    from factory.llm.client import LLMClient
    from factory.llm.ratelimit import RateLimiter

    providers = {
        "main": {"base_url": "https://main.test/v1", "api_key_env": "TEST_MAIN_KEY",
                 "requests_per_minute": 6000, "tokens_per_minute": tpm},
    }
    models = {"strong": {"provider": "main", "id": "vendor/large", "context": 8000, "max_tokens": 1000}}
    config = make_config(tmp_path, providers=providers, models=models,
                         default={"model": "strong", "fallbacks": []})
    return LLMClient(config, transport=httpx.MockTransport(router), sleep=clock.sleep, clock=clock,
                     limiter=RateLimiter(clock=clock, sleep=clock.sleep))


def test_tpm_waits_for_prompt_plus_max_tokens(tmp_path: Path) -> None:
    clock = _Clock()
    router = Router(main_test=[ok(content="a", usage={"prompt_tokens": 900, "completion_tokens": 600})])
    with _tpm_client(tmp_path, router, clock, tpm=2000) as client:
        _chat(client)  # estimate ~1000 (max_tokens) fits; actual 1500 is recorded
        assert clock.slept == []
        _chat(client)  # 1500 used + 1000+ estimate > 2000: wait for the window
    assert len(router.requests) == 2
    assert clock.slept and clock.slept[-1] == pytest.approx(60.0, abs=0.1)
    waits = [e.detail["rate_wait_ms"] for e in _events(tmp_path, "model_call")]
    assert waits[0] == 0 and waits[1] == pytest.approx(60_000, abs=100)


def test_tpm_counts_actual_usage_not_the_estimate(tmp_path: Path) -> None:
    clock = _Clock()
    router = Router(main_test=[ok(content="a", usage={"prompt_tokens": 10, "completion_tokens": 5})])
    with _tpm_client(tmp_path, router, clock, tpm=2100) as client:
        _chat(client)
        _chat(client)  # 15 used + ~1000 estimate fits: no wait
    assert max(clock.slept, default=0) < 1  # only the 10 ms rpm spacing


def test_tpm_failed_request_counts_its_prompt_only(tmp_path: Path) -> None:
    clock = _Clock()
    long_prompt = [{"role": "user", "content": "x" * 2000}]  # ~500 tokens
    router = Router(main_test=[status(400, text="bad request"), ok(content="a")])
    with _tpm_client(tmp_path, router, clock, tpm=2000) as client:
        with pytest.raises(ModelCallFailed):
            _chat(client, messages=long_prompt)
        _chat(client, messages=long_prompt)  # 500 (failed prompt) + 1500 estimate = 2000: fits
    assert max(clock.slept, default=0) < 1  # only the 10 ms rpm spacing


# --- max_tokens cap from tokens_per_minute (§9.1) ---------------------------


def _cap_config(tmp_path: Path, tpm: int | None, max_tokens: int | None = None):
    main = {"base_url": "https://main.test/v1", "api_key_env": "TEST_MAIN_KEY"}
    if tpm is not None:
        main["tokens_per_minute"] = tpm
    strong = {"provider": "main", "id": "vendor/large", "context": 128000}
    if max_tokens is not None:
        strong["max_tokens"] = max_tokens
    return make_config(
        tmp_path,
        providers={"main": main, "second": {"base_url": "https://second.test/v1", "api_key_env": "TEST_SECOND_KEY"}},
        models={"strong": strong, "other": {"provider": "second", "id": "vendor2/x", "context": 8000}},
    )


def _prompt(tokens: int) -> list[dict[str, str]]:
    return [{"role": "user", "content": "x" * (tokens * 4)}]  # 4 chars per estimated token


def test_cap_fits_prompt_plus_max_tokens_in_tpm(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=8000), router) as client:
        _chat(client, messages=_prompt(5000))  # default max_tokens 4096 > 8000 - 5000
    assert router.bodies()[0]["max_tokens"] == 3000


def test_no_tpm_no_cap(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=None), router) as client:
        _chat(client, messages=_prompt(30000))
    assert router.bodies()[0]["max_tokens"] == 4096


def test_cap_never_raises_max_tokens(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=8000, max_tokens=1000), router) as client:
        _chat(client, messages=_prompt(100))
    assert router.bodies()[0]["max_tokens"] == 1000


def test_cap_down_to_the_minimum_is_still_sent(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=8000), router) as client:
        _chat(client, messages=_prompt(8000 - MIN_MAX_TOKENS))
    assert router.bodies()[0]["max_tokens"] == MIN_MAX_TOKENS


def test_prompt_too_large_for_tpm_is_not_sent(tmp_path: Path) -> None:
    router = Router(main_test=[ok()], second_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=8000), router) as client:
        with pytest.raises(ContextTooLargeForProvider) as info:
            _chat(client, messages=_prompt(8000 - MIN_MAX_TOKENS + 1))
    assert router.requests == []  # not sent, and no fallback tried: the caller trims and retries
    exc = info.value
    assert (exc.model, exc.provider, exc.tokens_per_minute, exc.needed) == ("strong", "main", 8000, MIN_MAX_TOKENS)
    assert "Trim the context" in str(exc)
    [event] = _events(tmp_path, "error")
    assert event.model == "strong" and event.detail["reason"] == "context_too_large_for_provider"
    assert event.detail["prompt_tokens"] == exc.prompt_tokens and event.task == "T1"


def test_small_request_below_minimum_is_sent_if_it_fits(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=8000, max_tokens=256), router) as client:
        _chat(client, messages=_prompt(7600))  # 400 left: enough for the 256 asked
    assert router.bodies()[0]["max_tokens"] == 256


def test_grown_max_tokens_respects_tpm(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content=None, finish_reason="length"), ok(content="done")])
    with make_client(_cap_config(tmp_path, tpm=3000, max_tokens=1000), router) as client:
        _chat(client, messages=_prompt(1500))  # doubling wants 2000; only 1500 fits
    assert [b["max_tokens"] for b in router.bodies()] == [1000, 1500]


# --- max_tokens cap from the model's context (§9.1) -------------------------


def test_large_max_tokens_is_capped_by_context_room(tmp_path: Path) -> None:
    """max_tokens set to the whole context means "all the room the prompt leaves"."""
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=None, max_tokens=128000), router) as client:
        _chat(client, messages=_prompt(40000))
    assert router.bodies()[0]["max_tokens"] == 128000 - 40000 - int(40000 * PROMPT_ESTIMATE_MARGIN)


def test_context_cap_never_raises_max_tokens(tmp_path: Path) -> None:
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=None, max_tokens=8192), router) as client:
        _chat(client, messages=_prompt(1000))
    assert router.bodies()[0]["max_tokens"] == 8192


def test_overfull_context_still_sends_the_floor(tmp_path: Path) -> None:
    """A prompt that fills the context is not refused here: the provider's context-length
    error drives the trim path."""
    router = Router(main_test=[ok()])
    with make_client(_cap_config(tmp_path, tpm=None, max_tokens=128000), router) as client:
        _chat(client, messages=_prompt(120000))
    assert router.bodies()[0]["max_tokens"] == MIN_MAX_TOKENS


def test_truncated_at_the_full_context_room_falls_back_without_growing(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content=None, finish_reason="length")], second_test=[ok(content="from other")])
    with make_client(_cap_config(tmp_path, tpm=None, max_tokens=128000), router) as client:
        response = _chat(client, messages=_prompt(1000))
    assert response.content == "from other"  # no room to double: straight to the fallback
    assert [r.url.host for r in router.requests] == ["main.test", "second.test"]


def test_ping_reports_tpm_too_small(tmp_path: Path) -> None:
    router = Router(main_test=[ok(content="OK")])
    with make_client(_cap_config(tmp_path, tpm=100), router) as client:
        result = client.ping("strong")
    assert not result.ok and "tokens_per_minute" in result.detail and router.requests == []
