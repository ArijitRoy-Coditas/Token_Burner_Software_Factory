"""FakeLLM: scripted responses for offline tests (SPEC §9.4, NFR-9).

A provider with ``type: fake`` answers from
``tests/fixtures/fake/<scenario>/<role>-<n>.json`` where ``n`` counts that
role's calls from 1. A fixture file looks like::

    {"content": null,
     "tool_calls": [{"name": "finish", "arguments": {"status": "done", "summary": "…"}}],
     "usage": {"prompt_tokens": 100, "completion_tokens": 20}}

``usage`` is optional (tokens are then estimated). A call with no fixture
("unknown call") returns a ``finish`` with a minimal valid output for the role,
or the text ``OK`` when the request offers no tools (e.g. the doctor ping).
"""

import json
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from factory.models import REPO_MAP_HEADINGS, SPEC_HEADINGS

FIXTURES_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "fake"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FakeToolCall(_Strict):
    id: str | None = None
    name: str
    arguments: dict[str, Any] | str = Field(default_factory=dict)


class FakeUsage(_Strict):
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class FakeReply(_Strict):
    content: str | None = None
    tool_calls: list[FakeToolCall] = []
    usage: FakeUsage | None = None
    reasoning: str | None = None  # a reasoning model's thinking (never in the history)


def _sections(headings: tuple[str, ...]) -> str:
    return "\n\n".join(f"{h}\nnone (fake)" for h in headings) + "\n"


MINIMAL_OUTPUTS: dict[str, dict[str, Any]] = {
    "mapper": {"repo_map_md": _sections(REPO_MAP_HEADINGS)},
    "analyst": {
        "spec_md": "# Spec: fake\n\n" + _sections(SPEC_HEADINGS),
        "acceptance": [{
            "id": "AC-1", "statement": "fake criterion", "type": "logic",
            "source_quote": "fake", "how_to_verify": "fake",
        }],
    },
    "tester": {},
    "tester_recheck": {"decision": "keep", "reason": "fake"},
    "tester_compact": {},
    "planner": {"tasks": []},
    "builder": {"status": "done", "summary": "fake"},
    "reviewer": {"verdict": "approve"},
    "fixer": {},
    "qa": {"results": []},
    "ba": {"decision": "bug", "reason": "fake", "ticket_quote": ""},
    "qa_review": {"agree": False, "reason": "fake"},
}

class FakeLLM:
    """Scripted model. Thread-safe call counters, one per role."""

    def __init__(self, scenario: str | None, root: Path = FIXTURES_ROOT):
        self.scenario = scenario
        self.root = Path(root)
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def _next_index(self, role: str) -> int:
        with self._lock:
            self._counts[role] = self._counts.get(role, 0) + 1
            return self._counts[role]

    def _fixture(self, role: str, n: int) -> FakeReply | None:
        if not self.scenario:
            return None
        path = self.root / self.scenario / f"{role}-{n}.json"
        if not path.is_file():
            return None
        return FakeReply.model_validate_json(path.read_text(encoding="utf-8"))

    def _default(self, role: str, tools: list[dict[str, Any]] | None) -> FakeReply:
        if tools and role in MINIMAL_OUTPUTS:
            return FakeReply(tool_calls=[FakeToolCall(name="finish", arguments=MINIMAL_OUTPUTS[role])])
        return FakeReply(content="OK")

    def reply(
        self, role: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
    ) -> tuple[dict[str, Any], dict[str, int] | None]:
        """Return (assistant message in OpenAI format, usage or None)."""
        n = self._next_index(role)
        fake = self._fixture(role, n) or self._default(role, tools)
        message: dict[str, Any] = {"role": "assistant", "content": fake.content}
        if fake.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id or f"call_{role}_{n}_{i}",
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": call.arguments if isinstance(call.arguments, str)
                        else json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for i, call in enumerate(fake.tool_calls, start=1)
            ]
        if fake.reasoning:
            message["reasoning"] = fake.reasoning  # the client takes it out of the message
        return message, fake.usage.model_dump() if fake.usage else None
