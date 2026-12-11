"""Second real run fixes (SPEC §23.13): the provider never checks finish's
required fields, missing acceptance ids are filled by code, and a rejected
finish that Groq sends back as ``failed_generation`` is checked by our code."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from factory.engines.native import _salvaged_finish
from factory.llm.client import LLMClient, ToolCallRejected
from factory.models import AnalystOutput, BuilderOutput
from factory.tools.registry import finish_schema, tool_schemas, tools_for_role, without_required

from tests.test_models import SPEC_MD
from tests.test_native_engine import builder_job, engine_for, make_client, tool, write_fixture

MISSING_FIELDS = ("Tool call validation failed: tool call validation failed: parameters for tool finish did not "
                  "match schema: errors: [`/acceptance/0`: missing properties: 'id', 'type']")
UNKNOWN_JSON = ("Tool call validation failed: tool call validation failed: "
                "attempted to call tool 'json' which was not in request.tools")


def _keys(schema: Any) -> set[str]:
    if isinstance(schema, list):
        return set().union(*(_keys(x) for x in schema)) if schema else set()
    if not isinstance(schema, dict):
        return set()
    found = set(schema)
    for key, value in schema.items():
        if key in ("properties", "$defs"):
            found |= set().union(*(_keys(v) for v in value.values())) if value else set()
        else:
            found |= _keys(value)
    return found


def _raise_first(client: LLMClient, *errors: Exception) -> None:
    real, left = client.chat, list(errors)

    def chat(*args: Any, **kwargs: Any):
        if left:
            raise left.pop(0)
        return real(*args, **kwargs)

    client.chat = chat  # type: ignore[method-assign]


def _transcript(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "transcript.jsonl").read_text().splitlines()]


# --- schema ---------------------------------------------------------------------


def test_finish_schema_sends_no_required_lists_but_says_required() -> None:
    params = finish_schema(AnalystOutput)["function"]["parameters"]
    assert "required" not in _keys(params)
    criterion = params["$defs"]["AcceptanceCriterion"]["properties"]
    assert criterion["how_to_verify"]["description"].endswith("(required)")
    assert "required" not in params["properties"]["assumptions"].get("description", "")


def test_tool_schemas_keep_required() -> None:
    schemas = tool_schemas(tools_for_role("analyst"), AnalystOutput)
    assert any("required" in s["function"]["parameters"] for s in schemas[:-1])


def test_a_property_named_required_is_kept() -> None:
    schema = {"type": "object", "properties": {"required": {"type": "string"}}, "required": ["required"]}
    assert without_required(schema) == {"type": "object", "properties": {
        "required": {"type": "string", "description": "required"}}}


# --- ids filled by code -------------------------------------------------------------


def _criterion(**overrides: Any) -> dict[str, Any]:
    base = {"statement": "s", "type": "api", "source_quote": "q", "how_to_verify": "v"}
    return {**base, **overrides}


def test_missing_acceptance_ids_are_filled_in_order_skipping_used_ones() -> None:
    out = AnalystOutput.model_validate({"spec_md": SPEC_MD, "acceptance": [
        _criterion(), _criterion(id="AC-2"), _criterion(id=""), _criterion()]})
    assert [c.id for c in out.acceptance] == ["AC-1", "AC-2", "AC-3", "AC-4"]


def test_other_missing_fields_still_fail_with_their_names() -> None:
    with pytest.raises(ValidationError) as info:
        AnalystOutput.model_validate({"spec_md": SPEC_MD, "acceptance": [{"statement": "s"}]})
    text = str(info.value)
    assert "type" in text and "how_to_verify" in text and "source_quote" in text


# --- salvaging a rejected finish ------------------------------------------------------


def _salvage(detail: str, generation: str | None, output_model: type = BuilderOutput):
    exc = ToolCallRejected("m", detail, generation)
    return _salvaged_finish(exc, tool_schemas(tools_for_role("builder"), output_model), output_model, 1)


@pytest.mark.parametrize("generation", [
    '{"name": "finish", "arguments": {"status": "done", "summary": "ok"}}',
    '[{"name": "json", "parameters": {"status": "done", "summary": "ok"}}]',
    '{"name": "json", "arguments": "{\\"status\\": \\"done\\", \\"summary\\": \\"ok\\"}"}',
    '<|channel|>commentary to=json <|message|>{"status": "done", "summary": "ok"}',
])
def test_finish_arguments_are_recovered_from_failed_generation(generation: str) -> None:
    call = _salvage(UNKNOWN_JSON, generation)
    assert call is not None and call.name == "finish"
    assert json.loads(call.arguments) == {"status": "done", "summary": "ok"}


@pytest.mark.parametrize("detail, generation", [
    ("Tool call validation failed: parameters for tool list_files did not match schema: x",
     '{"name": "list_files", "arguments": {"depth": 5}}'),
    (UNKNOWN_JSON, '{"name": "read_file", "arguments": {"path": "a"}}'),
    (UNKNOWN_JSON, '{"path": "a.py"}'),  # nothing of the output model
    (UNKNOWN_JSON, "no json here"),
    (UNKNOWN_JSON, None),
])
def test_not_salvaged(detail: str, generation: str | None) -> None:
    assert _salvage(detail, generation) is None


def test_rejected_finish_is_validated_by_our_code_and_repaired(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    client = make_client(tmp_path, fixtures)
    _raise_first(client, ToolCallRejected("m", MISSING_FIELDS, '{"name": "finish", "arguments": {"status": "done"}}'))
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "done" and result.steps == 2
    tool_results = [x["content"] for x in _transcript(tmp_path) if x.get("role") == "tool"]
    assert "summary: Field required" in tool_results[0]  # our message, not the provider's


def test_salvaged_finish_that_validates_ends_the_job(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    client = make_client(tmp_path, tmp_path / "fx")  # no fixtures: the model is never asked again
    _raise_first(client, ToolCallRejected("m", UNKNOWN_JSON, '{"status": "done", "summary": "built it"}'))
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "done" and result.steps == 1
    assert result.output is not None and result.output.summary == "built it"


# --- "Parsing failed" (Groq output_parse_failed) ------------------------------------

GROQ_PARSE_ERROR = json.dumps({"error": {
    "message": "Parsing failed. The model generated output that could not be parsed. Please adjust your prompt. "
               "See 'failed_generation' for more details.",
    "type": "invalid_request_error", "code": "output_parse_failed",
    "failed_generation": '<|channel|>final<|message|>{"status": "done", "summary": "ok"}'}})


def test_groq_parse_failure_is_a_rejected_tool_call_with_its_generation() -> None:
    from factory.llm.client import _classify_status

    failure = _classify_status(400, GROQ_PARSE_ERROR, None)
    assert failure.kind == "tool_call"
    assert failure.failed_generation is not None and '"summary": "ok"' in failure.failed_generation


def test_unparsed_reply_note_lists_the_tools(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    fixtures = tmp_path / "fx"
    write_fixture(fixtures, "builder", 1, {"tool_calls": [tool("finish", status="done", summary="ok")]})
    client = make_client(tmp_path, fixtures)
    _raise_first(client, ToolCallRejected("m", "Parsing failed. The model generated output that could not be parsed.",
                                          "garbage without json"))
    result = engine_for(client).run(builder_job(repo))
    assert result.status == "done" and result.steps == 2
    notes = [x["content"] for x in _transcript(tmp_path) if x.get("role") == "user" and "could not read" in
             (x.get("content") or "")]
    assert len(notes) == 1 and "read_file" in notes[0] and "finish" in notes[0]
