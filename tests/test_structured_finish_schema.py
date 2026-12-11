import pytest

from factory.models import AnalystOutput, ROLE_OUTPUT_MODELS, TesterCompactOutput as CompactOutput
from factory.tools.registry import _inline_finish_defs, finish_schema, tool_schemas


def _parameters(output, structured):
    return finish_schema(output, structured=structured)["function"]["parameters"]


def test_analyst_acceptance_items_have_explicit_required_fields():
    params = _parameters(AnalystOutput, True)
    item = params["properties"]["acceptance"]["items"]
    assert set(item["required"]) == {"id", "statement", "type", "source_quote", "how_to_verify"}
    assert "acceptance" in params["required"]
    assert "$ref" not in str(params) and "$defs" not in params


def test_compact_tester_files_have_explicit_required_fields():
    params = _parameters(CompactOutput, True)
    assert set(params["properties"]["files"]["items"]["required"]) == {"target_path", "source", "covers"}


def test_all_current_finish_schemas_inline_without_changing_other_tools():
    for model in ROLE_OUTPUT_MODELS.values():
        assert "$ref" not in str(_parameters(model, True))
    old = tool_schemas(["read_file"], AnalystOutput)
    opt = tool_schemas(["read_file"], AnalystOutput, structured_finish=True)
    assert old[0] == opt[0]
    assert "required" not in old[-1]["function"]["parameters"]


@pytest.mark.parametrize("ref", ["#/$defs/loop", "https://example.invalid/schema"])
def test_finish_expansion_refuses_external_or_recursive_refs(ref):
    with pytest.raises(ValueError):
        _inline_finish_defs({"$defs": {"loop": {"$ref": ref}}, "$ref": ref})
