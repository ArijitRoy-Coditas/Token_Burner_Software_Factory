"""AnalystOutput structured finish fields sent as JSON-encoded strings (observed
live: NVIDIA Nemotron, run 20261211-194808-extend-this-fc6b): ``acceptance`` as a
JSON array string, ``blocking_question`` as the literal string "None". Decoded
once and bounded via ``decode_json_field``; nothing else is relaxed."""

import json

import pytest
from pydantic import ValidationError

from factory.models import (
    ANALYST_ACCEPTANCE_JSON_MAX_CHARS,
    SPEC_HEADINGS,
    AnalystOutput,
    check_source_quotes,
    decode_json_field,
)

SPEC = "# Spec: slugify\n\n" + "\n\n".join(f"{h}\nnone" for h in SPEC_HEADINGS) + "\n"
TICKET = "Extend this small existing Python repository with a standalone slugify.py."
CRITERIA = [{
    "id": "AC-1", "statement": 'slugify("Hello World") returns "hello-world"', "type": "logic",
    "source_quote": "Extend this small existing Python repository with a standalone slugify.py",
    "how_to_verify": "unit test",
}]
QUESTION = {"question": "Keep underscores?", "options": ["yes", "no"], "default": "no"}


def _finish(**fields: object) -> dict:
    return {"spec_md": SPEC, **fields}


def test_observed_payload_shape_validates_like_typed_fields() -> None:
    # Recorded shape: acceptance is a JSON array string, blocking_question is "None".
    observed = _finish(acceptance=json.dumps(CRITERIA), assumptions=["NFKD then drop Mn"],
                       blocking_question="None")
    out = AnalystOutput.model_validate(observed)
    typed = AnalystOutput.model_validate(_finish(acceptance=CRITERIA, assumptions=["NFKD then drop Mn"]))
    assert out == typed and out.blocking_question is None
    # The tool-call path: the finish arguments are themselves a JSON string.
    assert AnalystOutput.model_validate_json(json.dumps(observed)) == typed
    # The station's source-quote check still runs on decoded criteria.
    assert check_source_quotes(out.acceptance, TICKET) == []
    assert check_source_quotes(out.acceptance, "an unrelated ticket")


def test_blocking_question_accepts_object_string_null_and_none() -> None:
    for value in (json.dumps(QUESTION), QUESTION):
        assert AnalystOutput.model_validate(_finish(acceptance=CRITERIA, blocking_question=value)) \
            .blocking_question.default == "no"
    for value in ("null", None, "None"):
        assert AnalystOutput.model_validate(_finish(acceptance=CRITERIA, blocking_question=value)) \
            .blocking_question is None


def test_first_call_without_acceptance_still_fails() -> None:
    with pytest.raises(ValidationError, match="acceptance"):
        AnalystOutput.model_validate(_finish())


@pytest.mark.parametrize("acceptance", [
    "[]",                                                  # empty: min_length 1
    json.dumps(CRITERIA[0]),                               # object, not an array
    str(CRITERIA),                                         # Python literal syntax, not JSON
    json.dumps(json.dumps(CRITERIA)),                      # double-encoded: decoded once only
    "[" * 5000 + "]" * 5000,                               # overnested (recursion) → validation failure
    "[" * 20 + json.dumps(CRITERIA) + "]" * 20,            # deeper than the depth bound
    json.dumps([{**CRITERIA[0], "extra": 1}]),             # illegal field
    json.dumps([{**CRITERIA[0], "source_quote": None}]),   # quote rules still apply
    '[{"id": "AC-1", "id": "AC-2"}]',                      # duplicate keys
    '[{"id": "AC-1", "statement": NaN}]',                  # non-standard constant
    "x" * (ANALYST_ACCEPTANCE_JSON_MAX_CHARS + 1),         # over the bound
])
def test_bad_acceptance_strings_are_rejected(acceptance: str) -> None:
    with pytest.raises(ValidationError):
        AnalystOutput.model_validate(_finish(acceptance=acceptance))


@pytest.mark.parametrize("question", ["none", "", "[]", str(QUESTION), '{"question": "q"}', "Nothing"])
def test_bad_blocking_question_strings_are_rejected(question: str) -> None:
    with pytest.raises(ValidationError):
        AnalystOutput.model_validate(_finish(acceptance=CRITERIA, blocking_question=question))


def test_helper_leaves_non_strings_alone_and_types_strictly() -> None:
    assert decode_json_field([1], expected=list, max_chars=10, field="f") == [1]
    with pytest.raises(ValueError):
        decode_json_field("{}", expected=list, max_chars=10, field="f")
