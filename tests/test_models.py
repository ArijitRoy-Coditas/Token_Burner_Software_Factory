"""Round-trips of the SPEC §6 examples and the per-model validation rules."""

import json
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from factory import models as m

REPO_MAP = "\n\n".join(f"{h}\ntext" for h in m.REPO_MAP_HEADINGS)
SPEC_MD = "# Spec: Pricing\n\n" + "\n\n".join(f"{h}\ntext" for h in m.SPEC_HEADINGS)

EXAMPLES: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (m.TicketMeta, {"source": "file", "source_ref": "ticket.md", "received_at": "2026-12-12T14:30:05Z"}),
    (m.Commands, {
        "build": "npm run build",
        "test": "npx jest --ci --reporters=default --reporters=jest-junit",
        "test_single": "npx jest --ci --reporters=default --reporters=jest-junit {path}",
        "lint": "npm run lint", "start": "npm run dev", "start_url": "http://localhost:3000",
        "start_ready_regex": "ready|listening|started", "runner": "jest",
        "standards": ["sunset-ui:full"], "ui_auth": None,
    }),
    (m.Acceptance, {"criteria": [
        {"id": "AC-0", "statement": "Existing behaviour and existing tests keep working", "type": "non_functional",
         "source_quote": None, "how_to_verify": "ratchet"},
        {"id": "AC-1", "statement": "GET /api/plans returns 3 plans with name, price and features", "type": "api",
         "source_quote": "the pricing page shows three plans", "how_to_verify": "HTTP GET, check status 200 and array length 3"},
    ]}),
    (m.HiddenTestManifest, {
        "files": [{"target_path": "src/__tests__/plans.hidden.test.ts", "stored_as": "files/src/__tests__/plans.hidden.test.ts", "covers": ["AC-1", "AC-2"]}],
        "red_check": {"ran": True, "unexpected_passes": ["src/__tests__/plans.hidden.test.ts::AC-1: returns 3 plans"], "broken": []},
    }),
    (m.UiChecks, {"checks": [{
        "id": "UI-1", "covers": ["AC-4"], "path": "/pricing", "viewports": ["phone", "desktop"],
        "steps": [{"action": "click", "selector": "text=Pro"}, {"action": "fill", "selector": "#email", "value": "a@b.co"}],
        "expect": [
            {"type": "visible", "selector": "text=Pro"}, {"type": "text", "selector": "h1", "value": "Pricing"},
            {"type": "no_horizontal_scroll"}, {"type": "count", "selector": "[data-plan]", "value": 3},
        ],
        "auth": True,
    }]}),
    (m.Plan, {"tasks": [{
        "id": "T1", "title": "Define pricing API contract and shared types", "kind": "contract",
        "description": "what to do", "files_hint": ["src/types/plan.ts", "src/api/plans.ts"], "depends_on": [],
        "covers": ["AC-1"], "check": "test_single:src/__tests__/plans.test.ts", "parallel_safe": True,
    }]}),
    (m.BuilderReport, {
        "status": "done", "summary": "Added GET /api/plans and Plan type",
        "files_changed": ["src/api/plans.ts", "src/types/plan.ts"], "tests_added": ["src/__tests__/plans.test.ts"],
        "checks_run": [{"command": "test_single:src/__tests__/plans.test.ts", "exit_code": 0}],
        "notes": "Used existing fetch wrapper in src/lib/http.ts",
        "dependencies_requested": [{"name": "zod", "version": "3.23.8", "installed": True}],
    }),
    (m.Review, {
        "verdict": "changes",
        "issues": [{"severity": "blocking", "file": "src/api/plans.ts", "line": 12, "rule": "AGENTS.md: validate inputs", "message": "Query param not validated"}],
        "dependency_decisions": [{"name": "zod", "approved": True, "reason": "already used elsewhere"}],
    }),
    (m.GateResult, {
        "passed": False,
        "checks": [
            {"name": "build", "passed": True, "duration_s": 41.2},
            {"name": "tests", "passed": False, "passing": 120, "total": 124, "newly_failing": ["src/auth.test.ts::login works"], "output_tail": "..."},
            {"name": "ratchet", "passed": False, "lost": ["src/auth.test.ts::login works"]},
            {"name": "integrity", "passed": True, "violations": []},
            {"name": "secrets", "passed": True, "findings": []},
            {"name": "standards", "passed": True, "blocked": [], "warnings": [{"rule": "SUN-2", "file": "src/pages/Pricing.tsx", "line": 14, "message": "raw <button>"}]},
        ],
        "dependencies_installed": [{"name": "zod", "version": "3.23.8"}],
        "feedback_for_builder": "exact errors",
    }),
    (m.FinalGateResult, {
        "passed": False, "checks": [],
        "hidden_tests": [{"name": "src/x.hidden.test.ts::AC-1: returns 3 plans", "passed": False, "message": "expected 3", "covers": ["AC-1"]}],
        "ui": [{"check_id": "UI-1", "viewport": "phone", "passed": False, "failed_expectations": ["count [data-plan] = 2"],
                "screenshot": "screenshots/UI-1-phone.png", "a11y_violations": [{"id": "color-contrast", "impact": "serious"}]}],
    }),
    (m.RunState, {
        "run_id": "20261212-143005-pricing-a3f9", "team": "agent-grid", "phase": "building", "station": "build",
        "current_task": "T3",
        "tasks": [{"id": "T1", "title": "t", "status": "merged", "builder_runs": 1, "review_rounds": 1, "branch": "factory/x/T1", "commit": "abc123"}],
        "tester": {"status": "done", "files": 3, "ui_checks": 2},
        "tests": {"baseline_passing": 118, "passing": 124, "total": 126}, "hidden": {"passing": 0, "total": 9},
        "commits": 4, "tokens": {"in": 412000, "out": 38000}, "cost_usd": 0.0, "final_gate_cycles": 0,
        "ci_fix_cycles": 0, "open_questions": [], "stuck_on": None,
        "started_at": "2026-12-12T14:30:05Z", "updated_at": "2026-12-12T14:40:05Z",
    }),
    (m.Event, {"ts": "2026-12-12T14:30:05Z", "run_id": "20261212-143005-pricing-a3f9", "station": "build", "task": "T2",
               "role": "builder", "type": "model_call", "model": "main/model-a", "tokens_in": 5120, "tokens_out": 410,
               "cost_usd": 0, "duration_ms": 8123, "detail": {}}),
    (m.QuestionRecord, {"id": "Q1", "asked_at": "2026-12-12T14:30:05Z", "station": "analyst", "question": "Which?",
                        "options": ["A", "B"], "default": "A", "deadline": "2026-12-12T14:40:05Z"}),
    (m.AnswerRecord, {"id": "Q1", "answer": "B", "by": "operator", "at": "2026-12-12T14:35:00Z"}),
    (m.MapperOutput, {"repo_map_md": REPO_MAP, "commands": {"build": "npm run build", "ui_auth": {"kind": "route", "path": "/test/login?user=test"}}, "notes": ""}),
    (m.AnalystOutput, {"spec_md": SPEC_MD, "acceptance": [
        {"id": "AC-1", "statement": "s", "type": "api", "source_quote": "q", "how_to_verify": "v"}],
        "assumptions": ["a"], "blocking_question": {"question": "Which?", "options": ["A", "B", "C"], "default": "B"}}),
    (m.TesterOutput, {"files": [{"target_path": "src/__tests__/plans.hidden.test.ts", "covers": ["AC-1"]}], "ui_checks": [], "notes": ""}),
    (m.TesterRecheckOutput, {"decision": "keep", "reason": "matches spec"}),
    (m.PlannerOutput, {"tasks": [
        {"id": "T1", "title": "Contract", "kind": "contract", "description": "d", "check": "build"},
        {"id": "T2", "title": "Feature", "kind": "feature", "description": "d", "files_hint": ["src/a.ts"],
         "depends_on": ["T1"], "covers": ["AC-1"], "check": "test_single:src/a.test.ts", "parallel_safe": False},
    ]}),
    (m.BuilderOutput, {
        "status": "blocked", "summary": "Could not add endpoint", "files_changed": ["src/api/plans.ts"],
        "tests_added": [], "checks_run": [{"command": "build", "exit_code": 2}], "notes": "build tool missing",
    }),
    (m.Question, {"question": "Monthly or yearly prices?", "options": ["monthly", "yearly", "both"], "default": "both"}),
    (m.FixerOutput, {"tasks": [], "suspect_hidden_tests": ["a::AC-1: x"], "notes": ""}),
]


@pytest.mark.parametrize(("model", "data"), EXAMPLES, ids=[e[0].__name__ for e in EXAMPLES])
def test_round_trip(model: type[BaseModel], data: dict[str, Any]) -> None:
    parsed = model.model_validate(data)
    dumped = parsed.model_dump_json()
    again = model.model_validate_json(dumped)
    assert again == parsed
    assert json.loads(dumped) == json.loads(again.model_dump_json())


def test_state_tokens_serialise_as_in() -> None:
    data = next(d for model, d in EXAMPLES if model is m.RunState)
    state = m.RunState.model_validate(data)
    assert state.tokens.in_ == 412000
    assert json.loads(state.model_dump_json())["tokens"] == {"in": 412000, "out": 38000}


def _all_contracts(base: type[m.Contract] = m.Contract) -> list[type[m.Contract]]:
    found: list[type[m.Contract]] = []
    for sub in base.__subclasses__():
        found += [sub, *_all_contracts(sub)]
    return found


ALL_CONTRACTS = _all_contracts()


def test_every_section_6_model_is_a_contract() -> None:
    names = {c.__name__ for c in ALL_CONTRACTS}
    assert {
        "TicketMeta", "Commands", "Acceptance", "HiddenTestManifest", "UiChecks", "Plan", "BuilderReport",
        "Review", "GateResult", "FinalGateResult", "RunState", "Event", "QuestionRecord", "AnswerRecord",
        "Question", "MapperOutput", "AnalystOutput", "TesterOutput", "BuilderOutput", "TesterRecheckOutput",
        "FixerOutput",
    } <= names
    assert set(m.ROLE_OUTPUT_MODELS.values()) <= set(ALL_CONTRACTS)


@pytest.mark.parametrize("model", ALL_CONTRACTS, ids=[c.__name__ for c in ALL_CONTRACTS])
def test_every_model_exports_json_schema(model: type[m.Contract]) -> None:
    schema = model.model_json_schema()
    json.dumps(schema)
    assert schema["type"] == "object"
    assert schema.get("additionalProperties") is False  # unknown fields are rejected


def test_state_schema_uses_in_alias() -> None:
    schema = m.TokenCounts.model_json_schema()
    assert set(schema["properties"]) == {"in", "out"}


# --- §6.2 -----------------------------------------------------------------


@pytest.mark.parametrize(
    "auth",
    [
        {"kind": "cookie", "name": "session", "value": "test-session", "domain": "localhost"},
        {"kind": "route", "path": "/test/login?user=test"},
        {"kind": "env", "vars": {"AUTH_DISABLED": "true"}},
    ],
)
def test_ui_auth_kinds(auth: dict[str, Any]) -> None:
    commands = m.Commands(runner="pytest", ui_auth=auth)
    assert commands.ui_auth is not None and commands.ui_auth.kind == auth["kind"]


def test_ui_auth_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        m.Commands(runner="pytest", ui_auth={"kind": "password", "value": "x"})


def test_test_single_needs_path_placeholder() -> None:
    with pytest.raises(ValidationError, match=r"\{path\}"):
        m.Commands(runner="generic", test_single="make test")
    with pytest.raises(ValidationError, match=r"\{path\}"):
        m.MapperCommands(test_single="make test")


@pytest.mark.parametrize("entry", ["potato", "potato:half", "Potato:full", ""])
def test_bad_standards_entries(entry: str) -> None:
    with pytest.raises(ValidationError):
        m.Commands(runner="pytest", standards=[entry])


def test_install_is_code_owned_list() -> None:
    commands = m.Commands(runner="pytest", install=["python3 -m venv .venv", ".venv/bin/python -m pip install -r requirements.txt"])
    assert len(commands.install) == 2 and m.Commands(runner="go").install == []
    with pytest.raises(ValidationError):
        m.Commands(runner="pytest", install=[""])
    with pytest.raises(ValidationError):  # the Mapper never sets install
        m.MapperCommands(install=["npm ci"])


def test_bad_ready_regex() -> None:
    with pytest.raises(ValidationError, match="regex"):
        m.Commands(runner="pytest", start_ready_regex="(unclosed")


def test_repo_map_headings_required_and_ordered() -> None:
    assert m.check_repo_map_headings(REPO_MAP) == []
    swapped = REPO_MAP.replace("## Stack", "## TMP").replace("## Layout", "## Stack").replace("## TMP", "## Layout")
    assert m.check_repo_map_headings(swapped)
    assert m.check_repo_map_headings(REPO_MAP.replace("## Test auth\ntext", "text"))
    with pytest.raises(ValidationError):
        m.MapperOutput(repo_map_md="# Repo map\n## Stack\n")


def test_headings_inside_code_fences_are_ignored() -> None:
    assert m.check_repo_map_headings(REPO_MAP.replace("## Stack\ntext", "## Stack\n```\n## not a heading\n```")) == []


# --- §6.3 -----------------------------------------------------------------


def test_source_quote_null_only_for_ac0() -> None:
    with pytest.raises(ValidationError, match="only for AC-0"):
        m.AcceptanceCriterion(id="AC-1", statement="s", type="api", source_quote=None, how_to_verify="v")


def test_criterion_type_must_be_known() -> None:
    with pytest.raises(ValidationError):
        m.AcceptanceCriterion(id="AC-1", statement="s", type="perf", source_quote="q", how_to_verify="v")


def test_duplicate_ac_ids() -> None:
    c = {"id": "AC-1", "statement": "s", "type": "api", "source_quote": "q", "how_to_verify": "v"}
    with pytest.raises(ValidationError, match="duplicate"):
        m.Acceptance(criteria=[c, c])


def test_source_quote_substring_after_whitespace_normalisation() -> None:
    ticket = "As a visitor,\n  the pricing page   shows\tthree plans.\n"
    ok = m.AcceptanceCriterion(id="AC-1", statement="s", type="api", source_quote="the pricing page shows three plans", how_to_verify="v")
    bad = m.AcceptanceCriterion(id="AC-2", statement="s", type="api", source_quote="the pricing page shows four plans", how_to_verify="v")
    ac0 = m.AcceptanceCriterion(id="AC-0", statement="s", type="non_functional", source_quote=None, how_to_verify="v")
    errors = m.check_source_quotes([ok, bad, ac0], ticket)
    assert len(errors) == 1 and errors[0].startswith("AC-2:")


def test_spec_headings() -> None:
    assert m.check_spec_headings(SPEC_MD) == []
    assert m.check_spec_headings(SPEC_MD.replace("# Spec: Pricing", "# Pricing"))
    assert m.check_spec_headings(SPEC_MD.replace("## Out of scope\ntext\n\n", ""))
    swapped = SPEC_MD.replace("## Goal", "## TMP").replace("## UI changes", "## Goal").replace("## TMP", "## UI changes")
    assert m.check_spec_headings(swapped)


def test_extra_headings_are_allowed() -> None:
    assert m.check_repo_map_headings(REPO_MAP.replace("## Layout", "## Notes\nx\n\n## Layout") + "\n## Extra\n") == []
    assert m.check_spec_headings("Intro\n\n" + SPEC_MD.replace("## Goal", "## Background\nx\n\n## Goal") + "\n## Extra\n") == []
    assert m.MapperOutput(repo_map_md=REPO_MAP + "\n## Extra\n")


@pytest.mark.parametrize(
    ("type_", "quote"), [("api", None), ("non_functional", "existing tests keep working"), ("logic", "q")]
)
def test_ac0_must_be_non_functional_without_quote(type_: str, quote: str | None) -> None:
    with pytest.raises(ValidationError, match="AC-0 must have type 'non_functional' and source_quote null"):
        m.AcceptanceCriterion(id="AC-0", statement="s", type=type_, source_quote=quote, how_to_verify="v")


def test_analyst_must_not_add_ac0() -> None:
    with pytest.raises(ValidationError, match="AC-0"):
        m.AnalystOutput(spec_md=SPEC_MD, acceptance=[
            {"id": "AC-0", "statement": "s", "type": "non_functional", "source_quote": None, "how_to_verify": "v"}])


# --- §6.4 -----------------------------------------------------------------


@pytest.mark.parametrize("path", ["/etc/passwd", "../outside.test.ts", "src/../../x.ts", "C:\\x.ts", ""])
def test_hidden_test_paths_stay_inside(path: str) -> None:
    with pytest.raises(ValidationError):
        m.TesterFile(target_path=path, covers=["AC-1"])


@pytest.mark.parametrize(
    "stored_as", ["a.test.ts", "files/other/a.test.ts", "files/src/a.test.ts/", "files//src/a.test.ts", "src/files/a.test.ts"]
)
def test_stored_as_must_mirror_target_path(stored_as: str) -> None:
    with pytest.raises(ValidationError):
        m.HiddenTestFile(target_path="src/a.test.ts", stored_as=stored_as, covers=["AC-1"])
    assert m.HiddenTestFile(target_path="src/a.test.ts", stored_as="files/src/a.test.ts", covers=["AC-1"])


@pytest.mark.parametrize(
    "step",
    [{"action": "click"}, {"action": "fill", "selector": "#a"}, {"action": "goto"}, {"action": "hover", "selector": "a"}],
)
def test_invalid_ui_steps(step: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        m.UiStep.model_validate(step)


@pytest.mark.parametrize(
    "expectation",
    [{"type": "visible"}, {"type": "count", "selector": "li", "value": "3"}, {"type": "text", "selector": "h1"},
     {"type": "url", "value": 3}, {"type": "screenshot_matches"}],
)
def test_invalid_ui_expectations(expectation: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        m.UiExpectation.model_validate(expectation)


def test_ui_check_auth_defaults_false() -> None:
    check = m.UiCheck(id="UI-1", covers=["AC-1"], path="/", viewports=["desktop"], expect=[{"type": "no_console_errors"}])
    assert check.auth is False
    assert m.VIEWPORT_SIZES == {"phone": (390, 844), "desktop": (1440, 900)}


# --- §6.6, §6.8, §6.10, §6.11 ---------------------------------------------


def test_blocked_builder_needs_notes() -> None:
    with pytest.raises(ValidationError, match="notes"):
        m.BuilderOutput(status="blocked", summary="cannot", notes="  ")
    assert m.BuilderOutput(status="blocked", summary="cannot", notes="file missing").status == "blocked"


def test_builder_output_has_no_code_filled_fields() -> None:
    with pytest.raises(ValidationError):
        m.BuilderOutput.model_validate({"status": "done", "summary": "s", "dependencies_requested": []})


def test_hidden_test_message_is_capped_at_300_chars() -> None:
    result = m.HiddenTestResult(name="x", passed=False, message="e" * 5000)
    assert result.message is not None and len(result.message) == 300


def test_event_types() -> None:
    for t in ("retry", "fallback", "dependency", "tool_denied", "status_report"):
        assert t in m.EVENT_TYPES
    with pytest.raises(ValidationError):
        m.Event(ts="2026-12-12T14:30:05Z", run_id="r", type="chat")


@pytest.mark.parametrize(
    "q",
    [{"question": "Which?", "options": ["A"], "default": "A"},
     {"question": "Which?", "options": ["A", "B", "C", "D"], "default": "A"},
     {"question": "Which?", "options": ["A", "B"], "default": "C"},
     {"question": "Which?", "options": ["A", "A"], "default": "A"}],
)
def test_invalid_questions(q: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        m.Question.model_validate(q)


def test_task_state_counts_builder_runs() -> None:
    state = m.TaskState(id="T1", title="t")
    assert (state.status, state.builder_runs, state.review_rounds) == ("pending", 0, 0)


def test_source_quote_may_join_exact_excerpts_with_an_ellipsis() -> None:
    """§23.44: a criterion from several places quotes each one exactly."""
    ticket = "The manager can APPROVE or REJECT it, and a comment is required.\nOther text.\nThe balance is deducted only on approval."

    def crit(quote: str) -> m.AcceptanceCriterion:
        return m.AcceptanceCriterion(id="AC-1", statement="s", type="api", source_quote=quote, how_to_verify="v")

    ok = [
        "The manager can APPROVE or REJECT it … The balance is deducted only on approval.",
        "The manager can APPROVE or REJECT it... The balance is deducted",
        "… is deducted only on approval.",
    ]
    bad = [
        "The manager can APPROVE or REJECT it … The balance is deducted on approval.",  # a word dropped
        "The manager … balance",  # a one-word part
        " … ".join(["is deducted"] * 9),  # too many parts
        "…",
    ]
    assert m.check_source_quotes([crit(q) for q in ok], ticket) == []
    assert len(m.check_source_quotes([crit(q) for q in bad], ticket)) == len(bad)
