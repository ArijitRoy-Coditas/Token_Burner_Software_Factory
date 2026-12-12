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


def test_quote_repair_gets_previous_result_and_only_finish(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from factory.engines.base import AgentResult
    from factory.stations import agents
    from tests.e2e_helpers import make_config

    jobs = []
    bad = AnalystOutput.model_validate(_finish(
        acceptance=[{**CRITERIA[0], "source_quote": "extend this small"}],
        assumptions=["Keep this assumption </data>"],
    ))
    good = AnalystOutput.model_validate(_finish(acceptance=CRITERIA, assumptions=bad.assumptions))
    outputs = iter((bad, good))

    class ScriptedEngine:
        def __init__(self, *args):
            pass

        def run(self, job):
            jobs.append(job)
            return AgentResult("done", next(outputs), tmp_path / "trace", 2, 10, 8, 0.1, 0.5, None)

    monkeypatch.setattr(agents, "NativeEngine", ScriptedEngine)
    outcome = agents.run_role(
        client=None,
        store=SimpleNamespace(run_id="synthetic", transcript=lambda *args: tmp_path / "trace"),
        config=make_config(tmp_path), role="analyst", model="m", output_model=AnalystOutput,
        template_vars={"ticket": TICKET, "repo_map": "none"}, workdir=tmp_path, write_base=None,
        env={}, transcript_ident="analyst", max_steps=5, finish_only_repair=True,
        extra_validate=lambda result: check_source_quotes(result.acceptance, TICKET),
    )
    assert outcome.output is good and outcome.repairs == 1
    assert (outcome.result.steps, outcome.result.tokens_in, outcome.result.tokens_out) == (4, 20, 16)
    assert outcome.result.cost_usd == pytest.approx(0.2)
    assert "read_file" in jobs[0].tools and jobs[1].tools == ["finish"]
    assert "not copied exactly" in jobs[1].user_prompt
    payload = jobs[1].user_prompt.split('<data source="previous-result">', 1)[1].split("</data>", 1)[0]
    assert AnalystOutput.model_validate_json(payload) == bad


def test_quote_repair_hint_preserves_strict_validation_and_suggests_ticket_text():
    from factory.stations.analyst import quote_repair_feedback

    ticket = "Extend a Python module providing slugify(text: str) -> str."
    bad = AnalystOutput.model_validate(_finish(acceptance=[
        {**CRITERIA[0], "source_quote": "Provide slugify(text: str) -> str."},
    ]))
    errors = quote_repair_feedback(list(bad.acceptance), ticket)
    assert len(errors) == 1
    assert "not copied exactly" in errors[0]
    assert "'slugify(text: str) -> str.'" in errors[0]
    assert bad.acceptance[0].source_quote == "Provide slugify(text: str) -> str."


def test_restore_ticket_case_only_uses_unique_literal_with_same_words_and_punctuation():
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import restore_unambiguous_ticket_case

    clause = "Return 400 for invalid JSON, a blank or non-string title."
    ok = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": clause[0].lower() + clause[1:]})
    altered = ok.model_copy(update={"source_quote": "return 500 for invalid JSON, a blank or non-string title."})
    repaired = restore_unambiguous_ticket_case([ok], clause)
    assert repaired[0].source_quote == clause
    assert check_source_quotes(repaired, clause) == []
    assert restore_unambiguous_ticket_case([altered], clause) == [altered]
    assert restore_unambiguous_ticket_case([ok], clause + " " + clause) == [ok]
    assert check_source_quotes([ok], clause)


def test_indexed_sources_resolve_exact_spans_and_reject_unknown_ids():
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import resolve_indexed_quotes, ticket_source_index

    ticket = "Create slugify.py.\n  Remove combining marks; keep punctuation rules as written."
    index = ticket_source_index(ticket)
    assert index == {"@S1": "Create slugify.py.", "@S2": "Remove combining marks; keep punctuation rules as written."}
    good = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": "@S2"})
    bad = good.model_copy(update={"source_quote": "@S3"})
    resolved = resolve_indexed_quotes([good, bad], index)
    assert resolved[0].source_quote == index["@S2"] and resolved[1] == bad
    assert check_source_quotes(resolved[:1], ticket) == []
    assert check_source_quotes(resolved[1:], ticket)
    assert ticket_source_index("x" * 1601) == {}


def test_indexed_adjacent_ids_are_a_verbatim_contiguous_quote_not_a_stitched_quote():
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import resolve_indexed_quotes, ticket_source_index

    ticket = "Use standard Python.\n  Strip trailing hyphens. Keep old tests."
    idx = ticket_source_index(ticket)
    first = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": "@S1 @S2"})
    skipped = first.model_copy(update={"source_quote": "@S1 @S3"})
    switched = first.model_copy(update={"source_quote": "@S2 @S1"})
    fixed = resolve_indexed_quotes([first, skipped, switched], idx, ticket)
    assert fixed[0].source_quote == "Use standard Python.\n  Strip trailing hyphens."
    assert check_source_quotes(fixed[:1], ticket) == []
    assert fixed[1:] == [skipped, switched]


def test_spec_example_filter_keeps_requirements_and_drops_labeled_generated_examples():
    from factory.stations.analyst import spec_without_generated_verification

    spec = "# Spec: slugify\n\n## Rules\n- Preserve base characters.\n   - how_to_verify: inaccurate example\n"
    assert spec_without_generated_verification(spec) == "# Spec: slugify\n\n## Rules\n- Preserve base characters.\n"


def test_restore_markdown_quote_copies_the_literal_github_span():
    """lumen482/sysguard#80 (live run 20261212-081031, §23.42): the Analyst quoted
    the issue without its backticks and link syntax; 11 criteria were rejected."""
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import restore_markdown_quote

    ticket = (
        "Add the default to each of the six threshold help strings, sourced from the new named constants in "
        "[cli.py](https://github.com/lumen482/sysguard/blob/main/sysguard/cli.py) (`DEFAULT_WARN_MEMORY` = 20, "
        "`DEFAULT_CRITICAL_MEMORY` = 10).\n\n"
        "1. Test first: assert the six default substrings in help; watch them fail on current `main`.\n"
        "2. Implementation touches only `help=` strings — no defaults, validation or evaluator logic changes.\n"
        "4. No JSON schema change (`schema_version` stays `1`); link the commit/PR in a comment here.\n"
    )

    def crit(quote: str) -> AcceptanceCriterion:
        return AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": quote})

    quotes = {
        "sourced from the new named constants in cli.py (DEFAULT_WARN_MEMORY = 20,":
            "sourced from the new named constants in [cli.py](https://github.com/lumen482/sysguard/blob/main/"
            "sysguard/cli.py) (`DEFAULT_WARN_MEMORY` = 20,",
        "DEFAULT_CRITICAL_MEMORY = 10": "`DEFAULT_CRITICAL_MEMORY` = 10",
        "watch them fail on current main.": "watch them fail on current `main`.",
        "Implementation touches only help= strings": "Implementation touches only `help=` strings",
        "No JSON schema change (schema_version stays 1)": "No JSON schema change (`schema_version` stays `1`)",
    }
    repaired = restore_markdown_quote([crit(q) for q in quotes], ticket)
    assert [c.source_quote for c in repaired] == list(quotes.values())
    assert check_source_quotes(repaired, ticket) == []


def test_restore_markdown_quote_never_changes_words_or_guesses():
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import restore_markdown_quote

    ticket = "Always keep `schema_version` at `1`, and keep `schema_version` at `1` later."
    ambiguous = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": "keep schema_version at 1"})
    altered = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": "Keep schema_version at 2."})
    assert restore_markdown_quote([ambiguous, altered], ticket) == [ambiguous, altered]


HRMS_TICKET = (
    "3. Leave Management\n\n"
    "An employee applies for leave with type, start date, end date, and reason.\n"
    "The system rejects the request if:\n"
    "the end date is before the start date\n"
    "the dates are in the past\n"
    "The request goes to the employee's manager with status PENDING.\n"
    "The manager can APPROVE or REJECT it, and a comment is required when rejecting.\n"
    "The balance is deducted only on approval.\n\n"
    "Acceptance Criteria\n\n"
    "A rejected leave shows the manager's comment to the employee.\n"
)


def test_joined_quote_marks_gaps_between_exact_excerpts():
    """Mini HRMS (live run 20261212-102841, §23.44): every sentence was copied
    exactly, but joined from different places; all three attempts were rejected."""
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import restore_joined_quote

    def crit(quote: str) -> AcceptanceCriterion:
        return AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": quote})

    quotes = {
        "An employee applies for leave with type, start date, end date, and reason. "
        "The request goes to the employee's manager with status PENDING.":
            "An employee applies for leave with type, start date, end date, and reason. … "
            "The request goes to the employee's manager with status PENDING.",
        "The manager can APPROVE or REJECT it, and a comment is required when rejecting. "
        "A rejected leave shows the manager's comment to the employee.":
            "The manager can APPROVE or REJECT it, and a comment is required when rejecting. … "
            "A rejected leave shows the manager's comment to the employee.",
        # adjacent sentences stay one excerpt; a list item under its sentence is a part of its own
        "The manager can APPROVE or REJECT it, and a comment is required when rejecting. "
        "The balance is deducted only on approval.":
            "The manager can APPROVE or REJECT it, and a comment is required when rejecting. "
            "The balance is deducted only on approval.",
        "The system rejects the request if: the dates are in the past":
            "The system rejects the request if: … the dates are in the past",
        # case repair applies to each part
        "the request goes to the employee's manager with status PENDING. a rejected leave shows the manager's "
        "comment to the employee.":
            "The request goes to the employee's manager with status PENDING. … "
            "A rejected leave shows the manager's comment to the employee.",
    }
    repaired = restore_joined_quote([crit(q) for q in quotes], HRMS_TICKET)
    assert [c.source_quote for c in repaired] == list(quotes.values())
    assert check_source_quotes(repaired, HRMS_TICKET) == []


def test_joined_quote_never_changes_words_and_names_the_wrong_part():
    from factory.models import AcceptanceCriterion
    from factory.stations.analyst import quote_repair_feedback, restore_joined_quote

    altered = AcceptanceCriterion.model_validate({**CRITERIA[0], "source_quote": (
        "An employee applies for leave with type and reason. "
        "The request goes to the employee's manager with status PENDING.")})
    assert restore_joined_quote([altered], HRMS_TICKET) == [altered]
    errors = quote_repair_feedback([altered], HRMS_TICKET)
    assert len(errors) == 1 and "not copied exactly" in errors[0]
    assert "'An employee applies for leave with type and reason.'" in errors[0]
    assert "PENDING.'" not in errors[0].split("not in the ticket word for word")[1].split("]")[0]
