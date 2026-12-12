"""Model client (SPEC §9): chat(), retries, fallback, token accounting, cost.

One client per process. ``chat()`` tries the requested model, then each of
``default.fallbacks`` in order. Per model it follows the §9.2 table:

- HTTP 429: wait ``Retry-After`` (capped at RETRY_AFTER_MAX_S) if present, else
  2, 4, 8, 16, 32 s + jitter; after 5 retries, next model.
- HTTP 5xx, timeout, connection error, unreadable body: 2, 4, 8 s + jitter;
  after 3 retries, next model.
- HTTP 400 about context length: trim old tool results (``trim_tool_results``,
  in place) and retry once; if nothing can be trimmed or it fails again,
  ``ModelCallFailed``.
- HTTP 400 "tool call validation failed" / ``tool_use_failed`` (the provider
  checked the *model's* tool call against our schema and rejected it): raise
  ``ToolCallRejected`` with the provider's message at once; the agent loop tells
  the model what was wrong and retries the step once. Two exceptions: a call
  rejected only for its name (the model used a tool name it was trained on, e.g.
  ``json``) whose ``failed_generation`` resolves to an offered tool is used as that
  tool (``tool_text.salvage_tool_call``); and a model's second rejection in this
  process switches it to json tool mode and retries at once, so the provider stops
  validating its calls.
- Any other HTTP 4xx, or the API key is not set: ``ModelCallFailed`` at once. No
  retry and **no fallback**: a bad key, an unknown model id or a malformed request
  is not an outage, so it must never become "all models unavailable" (§16 a).
- A reply with no content and no tool call, cut off by ``finish_reason: length``
  (a reasoning model spent its budget thinking): retry once with double
  ``max_tokens``, capped by the room left in the model's context; if there is no
  room or it happens again, next model.
- Any other reply with no content and no tool call: retry once with a reminder;
  if the retry is empty too, it is returned as is (the agent loop counts it as a step).

Only outages — connection errors, timeouts, HTTP 429 and 5xx (and unreadable
bodies) — count towards "model unavailable": when every model in the chain ended
on an outage, ``ModelUnavailable`` (the orchestrator escalates); when any ended
otherwise (an empty reply cut off by length), ``ModelCallFailed``.

A separate reasoning field in the reply (``reasoning``, ``reasoning_content``,
``thinking``) is never content and never sent back in the history; it is kept
on ``ChatResponse.reasoning`` (capped) so the agent loop can write it to the
transcript for people to read (§23.15).
``<think>…</think>`` blocks inside ``content`` are removed too.

Model agnostic tool calling (§8.2): a model's ``tool_mode`` is ``native`` (OpenAI
``tools``) or ``json`` (tools described in the prompt, the call read back from the
text, ``llm/tool_text.py``). A native model whose server rejects ``tools`` (HTTP 400
"does not support tools", vLLM without a tool parser) is switched to json mode for
the rest of the process and the request retried at once. A native reply that carries
the call as text in ``content`` is read as that call. The history the agent loop
keeps is always in the native shape, so a fallback may use another mode.

Provider ``tokens_per_minute`` (§9.1): ``max_tokens`` is capped so the estimated
prompt + ``max_tokens`` fits the limit (never below MIN_MAX_TOKENS). If the prompt
alone leaves less than that, nothing is sent: ``ContextTooLargeForProvider`` is
raised at once (an ``error`` event, no fallback) so the agent loop can trim the
context and call again.

Every retry, fallback and answered request is an event in the run's
events.jsonl. The API key is read per request with ``secrets.get`` and only
ever placed in the Authorization header.
"""

import email.utils
import json
import random
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

import httpx

from factory import secrets
from factory.config import FactoryConfig, ModelConfig, ProviderConfig
from factory.events import EventWriter
from factory.llm.cache import ResponseCache, cache_key
from factory.llm.fake import FakeLLM
from factory.llm.pricing import cost_usd, estimate_completion_tokens, estimate_prompt_tokens
from factory.llm.ratelimit import RateLimiter
from factory.llm.tool_text import (
    parse_tool_call,
    resolve_tool_name,
    salvage_tool_call,
    strip_think,
    to_text_messages,
)
from factory.models import EventType
from factory.runstore import RunStore

Message = dict[str, Any]
Tools = list[dict[str, Any]] | None

DEFAULT_MAX_TOKENS = 4096
MIN_MAX_TOKENS = 512  # smallest max_tokens the tokens_per_minute cap leaves a request
RATE_LIMIT_BACKOFF_S = (2, 4, 8, 16, 32)
SERVER_BACKOFF_S = (2, 4, 8)
JITTER_MAX_S = 1.0
RETRY_AFTER_MAX_S = 120.0
REQUEST_TIMEOUT_S = 300.0
PING_TIMEOUT_S = 60.0
PING_MAX_TOKENS = 256  # room for reasoning models to think before answering
PING_PROMPT = "Reply with the word OK"
MAX_LISTED_MODELS = 5000  # list_models keeps at most this many ids
_PING_OK_RE = re.compile(r"\bOK\b", re.I)
TRIM_KEEP_LAST = 6
EMPTY_REMINDER = "Your reply was empty. Use a tool or call finish."
WARM_ROLES = frozenset({"analyst", "tester", "tester_recheck"})  # temperature 0.4
_CONTEXT_RE = re.compile(
    r"context[ _-]?(length|window)|maximum context|too many tokens|prompt is too long", re.I
)

MAX_FAILED_GENERATION_CHARS = 64000
MAX_REASONING_CHARS = 20000
REASONING_KEYS = ("reasoning", "reasoning_content", "thinking")
_TOOL_CALL_RE = re.compile(
    r"tool[ _]call validation failed|tool_use_failed|output_parse_failed|model generated output that could not be parsed",
    re.I,
)
_NO_TOOLS_RE = re.compile(  # the server cannot take OpenAI ``tools`` for this model
    r"does not support tools|tools? (?:are|is) not supported|not support(?:ed)? (?:for )?"
    r"(?:tools|tool calling|function calling)|auto\W{0,2} tool choice requires|"
    r"function calling is not (?:enabled|supported)", re.I)

FailureKind = Literal["rate_limit", "server", "context", "client", "tool_call", "no_tools"]
OUTAGE_KINDS = frozenset({"rate_limit", "server"})  # the only failures that fall back / escalate


class ModelUnavailable(Exception):
    """Every model in the chain failed (§9.2). ``reasons`` has one line per model."""

    def __init__(self, models: list[str], reasons: list[str]):
        super().__init__("all models unavailable: " + "; ".join(reasons))
        self.models = models
        self.reasons = reasons


class ModelCallFailed(Exception):
    """A request that waiting or another model will not fix (HTTP 4xx other than
    429, missing key, context still too long, empty replies). Ends the agent job;
    never escalated as an outage."""

    def __init__(self, model: str, reason: str):
        super().__init__(f"model {model!r}: {reason}")
        self.model = model
        self.reason = reason


class ToolCallRejected(ModelCallFailed):
    """The provider rejected the model's own tool call (e.g. Groq HTTP 400
    ``tool_use_failed``). ``detail`` is the provider's message, for the model;
    ``failed_generation`` is the model's rejected output when the provider sends
    it (Groq does), so the agent loop can check it itself."""

    def __init__(self, model: str, detail: str, failed_generation: str | None = None):
        super().__init__(model, f"provider rejected the tool call: {detail}")
        self.detail = detail
        self.failed_generation = failed_generation


class ContextTooLargeForProvider(Exception):
    """The prompt leaves too little of the provider's ``tokens_per_minute`` (or of the
    model's ``context``, whichever is smaller) for a reply. Not sent and not retried:
    the caller must trim the context and call again. ``tokens_per_minute`` holds the
    binding limit's value; ``limit_name`` says which one it is."""

    def __init__(self, model: str, provider: str, prompt_tokens: int, tokens_per_minute: int, needed: int,
                 limit_name: str = "tokens_per_minute"):
        owner = f"model {model!r}'s" if limit_name == "context" else f"provider {provider!r}'s"
        super().__init__(
            f"model {model!r}: estimated prompt of {prompt_tokens} tokens leaves "
            f"{tokens_per_minute - prompt_tokens} of {owner} {limit_name} "
            f"{tokens_per_minute}; a reply needs at least {needed}. Trim the context and retry."
        )
        self.limit_name = limit_name
        self.model = model
        self.provider = provider
        self.prompt_tokens = prompt_tokens
        self.tokens_per_minute = tokens_per_minute
        self.needed = needed


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text; the agent loop parses and validates it


@dataclass
class ChatResponse:
    model: str  # logical model that answered (a fallback, if the first failed)
    model_id: str
    content: str | None
    tool_calls: list[ToolCall]
    message: Message  # the assistant message, ready to append to the history
    tokens_in: int
    tokens_out: int
    estimated: bool
    cost_usd: float
    duration_ms: int
    cached: bool = False
    reasoning: str | None = None  # the model's thinking, for the transcript only
    tool_error: str | None = None  # json mode: why no tool call could be read from the reply

    @property
    def empty(self) -> bool:
        return not (self.content and self.content.strip()) and not self.tool_calls


class ModelListError(Exception):
    """``list_models`` failed; the message is safe to show (no key, provider text capped)."""


@dataclass
class PingResult:
    model: str
    ok: bool
    detail: str
    duration_ms: int


class _Failure(Exception):
    """One failed request, classified for the §9.2 table."""

    def __init__(self, kind: FailureKind, reason: str, retry_after: float | None = None,
                 failed_generation: str | None = None):
        super().__init__(reason)
        self.kind = kind
        self.retry_after = retry_after
        self.failed_generation = failed_generation


class _ModelFailed(Exception):
    """One model gave up; ``chat`` moves to the next fallback. ``outage`` is True
    only for connection errors, timeouts, 429 and 5xx (§16 a)."""

    def __init__(self, reason: str, outage: bool):
        super().__init__(reason)
        self.outage = outage


@dataclass
class _Call:
    """Context of one chat() call, for events."""

    role: str
    run_id: str | None
    task: str | None
    station: str | None
    spent_in: int = 0
    spent_out: int = 0
    spent_cost: float = 0.0
    estimated: bool = False


@dataclass
class _ModelState:
    """Retry bookkeeping for one model within one chat() call."""

    retries: dict[str, int] = field(default_factory=lambda: {"rate_limit": 0, "server": 0})
    trimmed: bool = False
    reminded: bool = False
    grown: bool = False  # max_tokens already doubled after a truncated empty reply


@dataclass
class _Reply:
    message: Message
    usage: dict[str, Any] | None
    duration_ms: int
    rate_wait_ms: int = 0
    finish_reason: str | None = None
    reasoning: str | None = None
    tool_error: str | None = None

    @property
    def truncated_empty(self) -> bool:
        """No content and no tool call because max_tokens ran out (reasoning models)."""
        content = self.message.get("content")
        blank = not (isinstance(content, str) and content.strip())
        return blank and not self.message.get("tool_calls") and self.finish_reason == "length"


# --- helpers ----------------------------------------------------------------


def temperature_for(role: str) -> float:
    return 0.4 if role in WARM_ROLES else 0.2


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP-date), or None."""
    if not value or not value.strip():
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def _summary(arguments: Any, limit: int = 80) -> str:
    text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def prompt_window(config: FactoryConfig, model: str) -> int:
    """Tokens one request to ``model`` may use (prompt + reply): its context, or its
    provider's ``tokens_per_minute`` when that is smaller (one request must fit it)."""
    cfg = config.models[model]
    tpm = config.providers[cfg.provider].tokens_per_minute
    return min(cfg.context, tpm) if tpm else cfg.context


def tool_call_labels(messages: list[Message]) -> dict[Any, str]:
    """tool_call_id -> ``<tool> <args summary>``, so a trimmed result still says what it was."""
    calls: dict[Any, str] = {}
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            calls[call.get("id")] = f"{function.get('name', 'tool')} {_summary(function.get('arguments', ''))}"
    return calls


def trim_tool_results(messages: list[Message], keep_last: int = TRIM_KEEP_LAST) -> int:
    """Replace every tool result older than the last ``keep_last`` messages with
    ``[trimmed: <tool> <args summary>]``, in place. System and user prompts are
    never tool results, so they stay. Returns how many results were trimmed."""
    calls = tool_call_labels(messages)
    trimmed = 0
    for i in range(max(0, len(messages) - keep_last)):
        message = messages[i]
        content = message.get("content")
        if message.get("role") != "tool" or (isinstance(content, str) and content.startswith("[trimmed:")):
            continue
        label = calls.get(message.get("tool_call_id"), "tool")
        messages[i] = {**message, "content": f"[trimmed: {label}]"}
        trimmed += 1
    return trimmed


def _normalise_tool_calls(raw: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for i, call in enumerate(raw or [], start=1):
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        arguments = function.get("arguments", "")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        calls.append({
            "id": str(call.get("id") or f"call_{i}"),
            "type": "function",
            "function": {"name": str(function.get("name", "")), "arguments": arguments},
        })
    return calls


def _assistant_message(content: Any, tool_calls: list[dict[str, Any]]) -> Message:
    message: Message = {"role": "assistant", "content": content if isinstance(content, str) else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return message


def _read_tool_text(reply: _Reply, mode: str, tools: Tools) -> _Reply:
    """Drop ``<think>`` blocks from the content; when the reply has no native tool call
    but its text holds one for a known tool, make that the call. In json mode a reply
    without a readable call gets ``tool_error`` (what the model must fix)."""
    message = {**reply.message, "content": strip_think(reply.message.get("content"))}
    names = _tool_names(tools)
    if names and message.get("tool_calls"):
        message["tool_calls"] = [_aliased(c, names) for c in message["tool_calls"]]
    if tools and not message.get("tool_calls") and message["content"]:
        found, error = parse_tool_call(message["content"], names)
        if found is not None:
            found["id"] = f"call_{uuid.uuid4().hex[:12]}"
            message = {**message, "content": None, "tool_calls": [found]}
        elif mode == "json":
            reply.tool_error = error
    reply.message = message
    return reply


def _tool_names(tools: Tools) -> set[str]:
    return {str((t.get("function") or {}).get("name")) for t in tools or []}


def _aliased(call: dict[str, Any], names: set[str]) -> dict[str, Any]:
    """``call`` renamed to the offered tool its name stands for (servers that do not
    validate pass a trained-in name like ``json`` through)."""
    name = call["function"]["name"]
    resolved = resolve_tool_name(name, names)
    if resolved is None or resolved == name:
        return call
    return {**call, "function": {**call["function"], "name": resolved}}


def _salvaged(failure: _Failure, tools: Tools) -> _Reply | None:
    """A reply carrying the rejected call under the offered tool's name, or None."""
    if failure.kind != "tool_call":
        return None
    found = salvage_tool_call(failure.failed_generation or "", _tool_names(tools))
    if found is None:
        return None
    found["id"] = f"call_{uuid.uuid4().hex[:12]}"
    return _Reply(_assistant_message(None, [found]), None, 0)


def _classify_status(status: int, text: str, retry_after: float | None) -> _Failure:
    snippet = " ".join(text.split())[:200]
    if status == 429:
        return _Failure("rate_limit", f"HTTP 429 {snippet}".strip(), retry_after)
    if status >= 500:
        return _Failure("server", f"HTTP {status} {snippet}".strip())
    if status == 400 and _TOOL_CALL_RE.search(text):
        return _Failure("tool_call", _provider_message(text), failed_generation=_failed_generation(text))
    if status == 400 and _NO_TOOLS_RE.search(text):
        return _Failure("no_tools", f"HTTP 400 tools not supported: {snippet}")
    if status == 400 and _CONTEXT_RE.search(text):
        return _Failure("context", f"HTTP 400 context length: {snippet}")
    return _Failure("client", f"HTTP {status} {snippet}".strip())


def _failed_generation(text: str, limit: int = MAX_FAILED_GENERATION_CHARS) -> str | None:
    """Groq's ``error.failed_generation`` (the model's rejected output), capped."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    error = body.get("error", body) if isinstance(body, dict) else None
    value = error.get("failed_generation") if isinstance(error, dict) else None
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _provider_message(text: str, limit: int = 500) -> str:
    """The ``error.message`` of a JSON error body (else the text), one line, capped."""
    message = text
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            message = error["message"]
    return " ".join(message.split())[:limit]


def _reasoning(raw: dict[str, Any]) -> str | None:
    """The reply's separate thinking text, if any (capped)."""
    for key in REASONING_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value[:MAX_REASONING_CHARS]
    return None


def _parse_body(
    response: httpx.Response, retry_after: float | None
) -> tuple[Message, dict[str, Any] | None, str | None]:
    """The assistant message, usage and finish_reason of a 2xx response. Only
    ``content`` and ``tool_calls`` are in the message; a reasoning field is left
    out (``_reply_reasoning`` reads it separately)."""
    try:
        body = response.json()
    except ValueError as exc:
        raise _Failure("server", "response body is not JSON") from exc
    if not isinstance(body, dict):
        raise _Failure("server", "response body is not a JSON object")
    choices = body.get("choices")
    if not choices:
        error = body.get("error")
        if isinstance(error, dict):  # some gateways send errors with HTTP 200
            code = error.get("code")
            status = code if isinstance(code, int) else 400 if code in ("tool_use_failed", "output_parse_failed") else 500
            raise _classify_status(status, json.dumps(error, ensure_ascii=False), retry_after)
        raise _Failure("server", "response has no choices")
    choice = choices[0] if isinstance(choices[0], dict) else {}
    raw = choice.get("message") or {}
    message = _assistant_message(raw.get("content"), _normalise_tool_calls(raw.get("tool_calls")))
    usage = body.get("usage")
    finish_reason = choice.get("finish_reason")
    return (message, usage if isinstance(usage, dict) else None,
            finish_reason if isinstance(finish_reason, str) else None)


def _reply_reasoning(response: httpx.Response) -> str | None:
    try:
        choice = (response.json().get("choices") or [{}])[0]
    except (ValueError, AttributeError, IndexError):
        return None
    raw = choice.get("message") if isinstance(choice, dict) else None
    return _reasoning(raw) if isinstance(raw, dict) else None


# --- client -----------------------------------------------------------------


def _tokens_used(usage: dict[str, Any] | None, prompt_estimate: int, message: Message) -> tuple[int, int, bool]:
    """(tokens_in, tokens_out, estimated): reported ``usage``, else 4-chars estimates."""
    usage = usage or {}
    tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
    estimated = not isinstance(tokens_in, int) or not isinstance(tokens_out, int)
    if not isinstance(tokens_in, int):
        tokens_in = prompt_estimate
    if not isinstance(tokens_out, int):
        tokens_out = estimate_completion_tokens(message)
    return tokens_in, tokens_out, estimated


class LLMClient:
    """OpenAI-compatible chat client over every provider in the config."""

    def __init__(
        self,
        config: FactoryConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        cache: ResponseCache | None = None,
        limiter: RateLimiter | None = None,
    ):
        self.config = config
        self._http = httpx.Client(transport=transport, timeout=REQUEST_TIMEOUT_S)
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self._limits = limiter or RateLimiter(clock=clock, sleep=sleep)
        self._fakes = {
            name: FakeLLM(p.scenario) for name, p in config.providers.items() if p.type == "fake"
        }
        if cache is None and config.cache.enabled:
            cache = ResponseCache(config.home_path() / "cache")
        self.cache = cache
        self._writers: dict[str, EventWriter] = {}
        self._writers_lock = threading.Lock()
        self._text_tools: set[str] = set()  # native models found not to take ``tools``: json mode
        self._rejections: dict[str, int] = {}  # provider-rejected tool calls per model, this process

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "LLMClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- public API -----------------------------------------------------------

    def chat(
        self,
        model: str,
        messages: list[Message],
        tools: Tools,
        mode: str,
        role: str,
        run_id: str | None,
        *,
        task: str | None = None,
        station: str | None = None,
        max_tokens: int | None = None,
    ) -> ChatResponse:
        """Send ``messages`` to ``model`` (falling back per §9.2). ``messages`` may be
        trimmed in place after a context-length error. ``run_id`` None = no events.
        ``mode`` is kept for the §9.1 signature: each model's own tool mode applies."""
        call = _Call(role=role, run_id=run_id, task=task, station=station)
        chain = self.fallback_chain(model)
        reasons: list[str] = []
        all_outages = True
        for i, name in enumerate(chain):
            try:
                return self._call_model(name, messages, tools, call, max_tokens)
            except ModelCallFailed as exc:
                self._emit("error", call, name, {
                    "reason": "tool_call_rejected" if isinstance(exc, ToolCallRejected) else "model_call_failed",
                    "error": str(exc)})
                raise
            except ContextTooLargeForProvider as exc:
                self._emit("error", call, name, {
                    "reason": "context_too_large_for_provider", "provider": exc.provider,
                    "prompt_tokens": exc.prompt_tokens, "tokens_per_minute": exc.tokens_per_minute,
                    "needed": exc.needed, "error": str(exc),
                })
                raise
            except _ModelFailed as exc:
                reasons.append(f"{name}: {exc}")
                all_outages = all_outages and exc.outage
                if i + 1 < len(chain):
                    self._emit("fallback", call, name, {"from": name, "to": chain[i + 1], "reason": str(exc)})
        if all_outages:
            raise ModelUnavailable(chain, reasons)
        failed = ModelCallFailed(chain[-1], "every model failed: " + "; ".join(reasons))
        self._emit("error", call, chain[-1], {"reason": "model_call_failed", "error": str(failed)})
        raise failed

    def fallback_chain(self, model: str) -> list[str]:
        if model not in self.config.models:
            raise KeyError(f"unknown model {model!r}")
        chain = [model]
        chain += [m for m in self.config.default.fallbacks if m not in chain]
        return chain

    def ping(self, model: str) -> PingResult:
        """One tiny request to one model (AC-1.2). Passes only if the reply contains
        the word OK. No fallback, no cache, no backoff retries; a reply cut off empty
        by max_tokens gets the one doubled-max_tokens retry that chat() also does."""
        cfg = self.config.models[model]
        messages: list[Message] = [{"role": "user", "content": PING_PROMPT}]
        limit = PING_MAX_TOKENS
        start = self._clock()
        try:
            reply = self._attempt(model, cfg, messages, None, "ping", limit, PING_TIMEOUT_S)
            if reply.truncated_empty and (grown := self._grown_max_tokens(cfg, limit, messages, None)):
                limit = grown
                reply = self._attempt(model, cfg, messages, None, "ping", limit, PING_TIMEOUT_S)
        except (_Failure, ContextTooLargeForProvider) as exc:
            return PingResult(model, False, str(exc), self._ms_since(start))
        content = reply.message.get("content") or ""
        if _PING_OK_RE.search(content):
            return PingResult(model, True, f"responded: {_summary(content, 40)!r}", reply.duration_ms)
        if reply.truncated_empty:
            detail = f"empty reply: finish_reason=length at max_tokens {limit} (reasoning used it all)"
        elif content.strip():
            detail = f"reply does not contain OK: {_summary(content, 40)!r}"
        else:
            detail = f"empty reply (finish_reason={reply.finish_reason})"
        return PingResult(model, False, detail, reply.duration_ms)

    def list_models(self, provider_name: str) -> list[str]:
        """``GET <base_url>/models`` for one OpenAI-compatible provider (Models page
        "Fetch models"): the sorted model ids. One request, no retry, no rate limiter.
        Raises ``ModelListError`` with the provider's error text, never the key."""
        provider = self.config.providers.get(provider_name)
        if provider is None:
            raise ModelListError(f"unknown provider {provider_name!r}")
        if provider.type != "openai" or not provider.base_url or not provider.api_key_env:
            raise ModelListError(f"provider {provider_name!r} has no model list (type {provider.type})")
        try:
            key = secrets.get(provider.api_key_env)
        except secrets.SecretNotSet as exc:
            raise ModelListError(f"{provider.api_key_env} is not set") from exc
        url = provider.base_url.rstrip("/") + "/models"
        try:
            response = self._http.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=PING_TIMEOUT_S)
        except httpx.TimeoutException as exc:
            raise ModelListError(f"timeout: {type(exc).__name__}") from exc
        except httpx.TransportError as exc:
            raise ModelListError(f"connection error: {type(exc).__name__}") from exc
        if not response.is_success:
            raise ModelListError(f"HTTP {response.status_code} {_provider_message(response.text)}".strip())
        try:
            data = response.json()
        except ValueError as exc:
            raise ModelListError("the provider's reply is not JSON") from exc
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ModelListError("the provider's reply has no model list (expected {\"data\": [...]})")
        ids = {item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)}
        return sorted(ids)[:MAX_LISTED_MODELS]

    # -- one model ------------------------------------------------------------

    def _call_model(
        self, name: str, messages: list[Message], tools: Tools, call: _Call, max_tokens: int | None
    ) -> ChatResponse:
        cfg = self.config.models[name]
        cached = self._from_cache(name, cfg, messages, tools, call)
        if cached is not None:
            return cached
        state = _ModelState()
        limit = max_tokens or cfg.max_tokens or DEFAULT_MAX_TOKENS
        extra: list[Message] = []  # the empty-reply reminder; never saved in the history
        while True:
            try:
                reply = self._attempt(name, cfg, messages + extra, tools, call.role, limit, None)
            except _Failure as failure:
                reply = _salvaged(failure, tools)
                if reply is None:
                    self._recover(name, failure, messages, call, state)
                    continue
            response = self._account(name, cfg, messages + extra, tools, reply, call)
            if reply.truncated_empty:
                limit = self._grow(name, cfg, limit, messages + extra, tools, call, state)
                continue
            if response.empty and not state.reminded:
                state.reminded = True
                extra = [{"role": "user", "content": EMPTY_REMINDER}]
                self._emit_retry(call, name, "empty_response", 0.0, {})
                continue
            if not response.empty:
                self._to_cache(cfg, messages, tools, response)
            return response

    def _recover(self, name: str, failure: _Failure, messages: list[Message], call: _Call,
                 state: _ModelState) -> None:
        """Trim or wait so the next try can succeed. An outage that is out of retries
        raises _ModelFailed (next model); anything else raises ModelCallFailed /
        ToolCallRejected at once (no fallback, never an outage)."""
        if failure.kind == "tool_call":
            self._rejections[name] = self._rejections.get(name, 0) + 1
            if self._rejections[name] < 2 or self.tool_mode(name) == "json":
                raise ToolCallRejected(name, str(failure), failure.failed_generation) from failure
            self._text_tools.add(name)  # the provider keeps refusing its calls: read them as text
            self._emit_retry(call, name, "tool_calls_rejected", 0.0, {"error": str(failure), "tool_mode": "json"})
            return
        if failure.kind == "no_tools" and self.tool_mode(name) == "native":
            self._text_tools.add(name)  # retried at once, with the tools in the prompt
            self._emit_retry(call, name, "tools_unsupported", 0.0, {"error": str(failure), "tool_mode": "json"})
            return
        if failure.kind == "context" and not state.trimmed:
            state.trimmed = True
            count = trim_tool_results(messages)
            if not count:
                raise ModelCallFailed(name, f"{failure} (nothing left to trim)") from failure
            self._emit_retry(call, name, "context_length", 0.0, {"trimmed": count})
            return
        if failure.kind not in OUTAGE_KINDS:
            raise ModelCallFailed(name, str(failure)) from failure
        wait = self._retry_wait(failure, state.retries)
        if wait is None:
            raise _ModelFailed(str(failure), outage=True) from failure
        attempt = state.retries[failure.kind]
        self._emit_retry(call, name, failure.kind, wait, {"error": str(failure), "attempt": attempt})
        self._sleep(wait)

    def _grow(self, name: str, cfg: ModelConfig, limit: int, sent: list[Message], tools: Tools,
              call: _Call, state: _ModelState) -> int:
        """New max_tokens after a truncated empty reply; _ModelFailed if already grown or no room."""
        grown = None if state.grown else self._grown_max_tokens(cfg, limit, sent, tools)
        if grown is None:
            again = "again " if state.grown else ""
            raise _ModelFailed(f"empty reply cut off by max_tokens {limit} {again}(finish_reason=length)",
                               outage=False)
        state.grown = True
        self._emit_retry(call, name, "length", 0.0, {"max_tokens": grown, "previous_max_tokens": limit})
        return grown

    def _grown_max_tokens(self, cfg: ModelConfig, limit: int, sent: list[Message], tools: Tools) -> int | None:
        """Double ``limit``, capped by the context (and tokens_per_minute) left after the
        prompt; None if it cannot grow."""
        prompt = estimate_prompt_tokens(sent, tools)
        room = cfg.context - prompt
        tpm = self.config.providers[cfg.provider].tokens_per_minute
        if tpm is not None:
            room = min(room, tpm - prompt)
        grown = min(limit * 2, room)
        return grown if grown > limit else None

    def _capped_max_tokens(self, name: str, cfg: ModelConfig, messages: list[Message], tools: Tools,
                           limit: int) -> int:
        """``limit`` capped so prompt + max_tokens fits the model's context and the
        provider's tokens_per_minute (small open-weight servers reject a request whose
        prompt + max_tokens exceeds the context). Raises ContextTooLargeForProvider when
        the room left is below MIN_MAX_TOKENS (or below ``limit``, if a request asks for less)."""
        tpm = self.config.providers[cfg.provider].tokens_per_minute
        limit_name, cap = ("tokens_per_minute", tpm) if tpm is not None and tpm < cfg.context \
            else ("context", cfg.context)
        prompt = estimate_prompt_tokens(messages, tools)
        needed = min(MIN_MAX_TOKENS, limit)
        if cap - prompt < needed:
            raise ContextTooLargeForProvider(name, cfg.provider, prompt, cap, needed, limit_name)
        return min(limit, cap - prompt)

    def _retry_wait(self, failure: _Failure, retries: dict[str, int]) -> float | None:
        """Seconds to wait before the next try, or None when retries are used up."""
        schedule = {"rate_limit": RATE_LIMIT_BACKOFF_S, "server": SERVER_BACKOFF_S}.get(failure.kind)
        if schedule is None:
            return None
        n = retries[failure.kind]
        if n >= len(schedule):
            return None
        retries[failure.kind] = n + 1
        if failure.kind == "rate_limit" and failure.retry_after is not None:
            return min(failure.retry_after, RETRY_AFTER_MAX_S)
        return schedule[n] + self._rng.uniform(0, JITTER_MAX_S)

    def _attempt(
        self,
        name: str,
        cfg: ModelConfig,
        messages: list[Message],
        tools: Tools,
        role: str,
        max_tokens: int | None,
        timeout: float | None,
    ) -> _Reply:
        provider = self.config.providers[cfg.provider]
        limit = max_tokens or cfg.max_tokens or DEFAULT_MAX_TOKENS
        max_tokens = self._capped_max_tokens(name, cfg, messages, tools, limit)
        mode = self.tool_mode(name)
        sent = to_text_messages(messages, tools) if mode == "json" and tools else messages
        if provider.type == "fake":
            start = self._clock()
            message, usage = self._fakes[cfg.provider].reply(role, sent, tools)
            reasoning = _reasoning(message)
            for key in REASONING_KEYS:
                message.pop(key, None)
            return _read_tool_text(_Reply(message, usage, self._ms_since(start), reasoning=reasoning), mode, tools)
        payload: dict[str, Any] = {
            "model": cfg.id,
            "messages": sent,
            "temperature": temperature_for(role),
            "max_tokens": max_tokens,
        }
        if tools and mode == "native":
            payload["tools"] = tools
        return _read_tool_text(self._post(cfg.provider, provider, payload, timeout), mode, tools)

    def tool_mode(self, name: str) -> str:
        """``json`` if configured, or learned for this model in this process; else ``native``."""
        return "json" if self.config.models[name].tool_mode == "json" or name in self._text_tools else "native"

    def _post(self, name: str, provider: ProviderConfig, payload: dict[str, Any], timeout: float | None) -> _Reply:
        if not provider.base_url or not provider.api_key_env:
            raise _Failure("client", f"provider {name!r} has no base_url or api_key_env")
        try:
            key = secrets.get(provider.api_key_env)
        except secrets.SecretNotSet as exc:
            raise _Failure("client", f"API key not set ({provider.api_key_env})") from exc
        limiter = self._limits.for_provider(
            name, provider.requests_per_minute, provider.max_concurrent, provider.tokens_per_minute
        )
        url = provider.base_url.rstrip("/") + "/chat/completions"
        prompt_tokens = estimate_prompt_tokens(payload["messages"], payload.get("tools"))
        with limiter.acquire(prompt_tokens + payload["max_tokens"]) as permit:
            used = prompt_tokens  # a failed request counts its prompt only
            try:
                start = self._clock()
                try:
                    response = self._http.post(
                        url,
                        json=payload,
                        headers={"Authorization": f"Bearer {key}"},
                        timeout=timeout or REQUEST_TIMEOUT_S,
                    )
                except httpx.TimeoutException as exc:
                    raise _Failure("server", f"timeout: {type(exc).__name__}") from exc
                except httpx.TransportError as exc:
                    raise _Failure("server", f"connection error: {type(exc).__name__}") from exc
                duration_ms = self._ms_since(start)
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                if not response.is_success:
                    raise _classify_status(response.status_code, response.text, retry_after)
                message, usage, finish_reason = _parse_body(response, retry_after)
                reasoning = _reply_reasoning(response)
                used = sum(_tokens_used(usage, prompt_tokens, message)[:2])
            finally:
                permit.record(used)
        return _Reply(message, usage, duration_ms, int(permit.waited * 1000), finish_reason, reasoning)

    # -- accounting, cache, events ----------------------------------------------

    def _account(
        self, name: str, cfg: ModelConfig, sent: list[Message], tools: Tools, reply: _Reply, call: _Call
    ) -> ChatResponse:
        tokens_in, tokens_out, estimated = _tokens_used(
            reply.usage, estimate_prompt_tokens(sent, tools), reply.message
        )
        cost = cost_usd(cfg, tokens_in, tokens_out)
        call.spent_in += tokens_in
        call.spent_out += tokens_out
        call.spent_cost += cost
        call.estimated = call.estimated or estimated
        self._emit(
            "model_call", call, name,
            {"model_id": cfg.id, "provider": cfg.provider, "estimated": estimated,
             "rate_wait_ms": reply.rate_wait_ms},
            tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost, duration_ms=reply.duration_ms,
        )
        response = self._response(name, cfg, reply.message, call, reply.duration_ms, reasoning=reply.reasoning)
        response.tool_error = reply.tool_error
        return response

    def _response(self, name: str, cfg: ModelConfig, message: Message, call: _Call,
                  duration_ms: int, cached: bool = False, reasoning: str | None = None) -> ChatResponse:
        tool_calls = [
            ToolCall(c["id"], c["function"]["name"], c["function"]["arguments"])
            for c in message.get("tool_calls") or []
        ]
        return ChatResponse(
            model=name, model_id=cfg.id, content=message.get("content"), tool_calls=tool_calls,
            message=message, tokens_in=call.spent_in, tokens_out=call.spent_out,
            estimated=call.estimated, cost_usd=call.spent_cost, duration_ms=duration_ms, cached=cached,
            reasoning=reasoning,
        )

    def _from_cache(self, name: str, cfg: ModelConfig, messages: list[Message], tools: Tools,
                    call: _Call) -> ChatResponse | None:
        if self.cache is None:
            return None
        message = self.cache.get(cache_key(cfg.id, messages, tools))
        if message is None:
            return None
        self._emit("model_call", call, name, {"model_id": cfg.id, "provider": cfg.provider, "cached": True},
                   tokens_in=0, tokens_out=0, cost_usd=0.0, duration_ms=0)
        return self._response(name, cfg, message, call, 0, cached=True)

    def _to_cache(self, cfg: ModelConfig, messages: list[Message], tools: Tools, response: ChatResponse) -> None:
        if self.cache is not None:
            self.cache.put(cache_key(cfg.id, messages, tools), response.message)

    def _writer(self, run_id: str) -> EventWriter:
        with self._writers_lock:
            writer = self._writers.get(run_id)
            if writer is None:
                store = RunStore(self.config.home_path(), run_id)
                writer = EventWriter(store.events_jsonl, run_id)
                self._writers[run_id] = writer
            return writer

    def _emit(self, type: EventType, call: _Call, model: str, detail: dict[str, Any], **fields: Any) -> None:
        if call.run_id is None:
            return
        self._writer(call.run_id).emit(
            type, station=call.station, task=call.task, role=call.role, model=model, detail=detail, **fields
        )

    def _emit_retry(self, call: _Call, model: str, reason: str, wait_s: float, detail: dict[str, Any]) -> None:
        self._emit("retry", call, model, {"reason": reason, "wait_s": round(wait_s, 2), **detail})

    def _ms_since(self, start: float) -> int:
        return int((self._clock() - start) * 1000)
