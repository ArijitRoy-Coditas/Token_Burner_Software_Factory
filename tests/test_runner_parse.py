"""Runner result parsing (SPEC §11.6): JUnit XML / ``go -json`` / jest JSON to
``classname::name`` test ids, generic failure-count and lint-count fallbacks, and
the adapter writing its own ``test`` commands into commands.json.

Pure parsers over fixture documents, so jest/vitest/maven/go are covered without
their toolchains installed (no subprocess, no network)."""

from factory.gates.runner import (
    parse_failure_count,
    parse_go_json,
    parse_junit_text,
    parse_lint_errors,
    run_tests,  # noqa: F401  (kept importable; exercised in test_gate_commit)
    write_test_commands,
)
from factory.gates.runner import _parse_jest_json as parse_jest_json
from factory.models import Commands

JEST_JUNIT = """<?xml version="1.0"?>
<testsuites>
  <testsuite name="plans">
    <testcase classname="Plans returns 3 plans" name="returns 3 plans" file="src/__tests__/plans.test.ts"/>
    <testcase classname="Plans rejects bad input" name="rejects bad input" file="src/__tests__/plans.test.ts">
      <failure>expected 400</failure>
    </testcase>
    <testcase classname="Plans todo" name="todo" file="src/__tests__/plans.test.ts">
      <skipped/>
    </testcase>
  </testsuite>
</testsuites>
"""

PYTEST_JUNIT = """<?xml version="1.0"?>
<testsuite>
  <testcase classname="tests.test_math" name="test_add"/>
  <testcase classname="tests.test_math" name="test_div"><error>ZeroDivisionError</error></testcase>
</testsuite>
"""


def test_parse_jest_junit_to_ids_and_rerun_args() -> None:
    passing, failing, skipped, rerun = parse_junit_text(JEST_JUNIT, "jest")
    assert passing == {"Plans returns 3 plans::returns 3 plans"}
    assert failing == {"Plans rejects bad input::rejects bad input"}
    assert skipped == {"Plans todo::todo"}
    # jest re-runs a whole file, so the rerun arg is the file path (§11.2 flaky re-run).
    assert rerun["Plans returns 3 plans::returns 3 plans"] == "src/__tests__/plans.test.ts"


def test_parse_pytest_junit_rerun_arg_is_a_node_id() -> None:
    passing, failing, _, rerun = parse_junit_text(PYTEST_JUNIT, "pytest")
    assert passing == {"tests.test_math::test_add"}
    assert failing == {"tests.test_math::test_div"}
    assert rerun["tests.test_math::test_add"] == "tests/test_math.py::test_add"


def test_parse_maven_rerun_arg_is_class_hash_method() -> None:
    xml = '<testsuite><testcase classname="com.app.AppTest" name="adds"/></testsuite>'
    _, _, _, rerun = parse_junit_text(xml, "maven")
    assert rerun["com.app.AppTest::adds"] == "com.app.AppTest#adds"


def test_parse_junit_ignores_malformed_xml() -> None:
    assert parse_junit_text("<not valid", "pytest") == (set(), set(), set(), {})


def test_parse_go_json() -> None:
    stream = "\n".join([
        '{"Action":"pass","Package":"example/pkg","Test":"TestAdd"}',
        '{"Action":"fail","Package":"example/pkg","Test":"TestDiv"}',
        '{"Action":"skip","Package":"example/pkg","Test":"TestSkip"}',
        '{"Action":"output","Package":"example/pkg","Output":"ok\\n"}',
        "not json",
    ])
    passing, failing, skipped, rerun = parse_go_json(stream)
    assert passing == {"example/pkg::TestAdd"}
    assert failing == {"example/pkg::TestDiv"}
    assert skipped == {"example/pkg::TestSkip"}
    assert rerun["example/pkg::TestAdd"] == "TestAdd"


def test_parse_jest_json_fallback() -> None:
    text = """{"testResults":[{"name":"/w/src/a.test.ts","assertionResults":[
      {"fullName":"a works","title":"works","status":"passed"},
      {"fullName":"a breaks","title":"breaks","status":"failed"},
      {"fullName":"a later","title":"later","status":"pending"}
    ]}]}"""
    passing, failing, skipped, rerun = parse_jest_json(text, "jest")
    assert passing == {"/w/src/a.test.ts::a works"}
    assert failing == {"/w/src/a.test.ts::a breaks"}
    assert skipped == {"/w/src/a.test.ts::a later"}
    assert rerun["/w/src/a.test.ts::a works"] == "/w/src/a.test.ts"


def test_generic_failure_and_lint_count_parsing() -> None:
    assert parse_failure_count("Tests: 3 failed, 10 passed") == 3
    assert parse_failure_count("2 failing") == 2
    assert parse_failure_count("all good") is None
    assert parse_lint_errors("✖ 7 problems (3 errors, 4 warnings)") == 3
    assert parse_lint_errors("Found 5 errors") == 5
    assert parse_lint_errors("no summary") is None


def test_adapter_overrides_mapper_test_commands_for_known_runners() -> None:
    mapper = Commands(runner="jest", test="npm test", test_single="npm test {path}")
    written = write_test_commands(mapper)
    assert written.test == "npx jest --ci --reporters=default --reporters=jest-junit"
    assert written.test_single.endswith("{path}")


def test_adapter_keeps_mapper_commands_for_generic_runner() -> None:
    mapper = Commands(runner="generic", test="make test", test_single="make test ONE={path}")
    written = write_test_commands(mapper)
    assert written.test == "make test" and written.test_single == "make test ONE={path}"
