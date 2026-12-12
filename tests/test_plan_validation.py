from typing import Any

import pytest
from pydantic import ValidationError

from factory import models as m


def crit(ac_id: str, type_: str = "api") -> m.AcceptanceCriterion:
    return m.AcceptanceCriterion(
        id=ac_id, statement="s", type=type_, source_quote="q", how_to_verify="v"
    )


def task(task_id: str, deps: list[str] | None = None, covers: list[str] | None = None, kind: str = "feature", **kw: Any) -> m.Task:
    return m.Task(
        id=task_id, title=f"title {task_id}", kind=kind, description="do it",
        depends_on=deps or [], covers=covers or [], check=kw.pop("check", "test"), **kw,
    )


CRITERIA = [crit("AC-1"), crit("AC-2", "logic"), crit("AC-3", "ui"), crit("AC-4", "non_functional")]


def plan(*tasks: m.Task) -> m.Plan:
    return m.Plan(tasks=list(tasks))


def test_valid_plan() -> None:
    p = plan(
        task("T1", kind="contract", covers=["AC-1"]),
        task("T2", ["T1"], ["AC-2"]),
        task("T3", ["T2"], ["AC-3"]),
    )
    assert m.validate_plan(p, CRITERIA) == []
    assert m.validate_plan(p, m.Acceptance(criteria=CRITERIA)) == []


def test_non_functional_need_not_be_covered() -> None:
    p = plan(task("T1", covers=["AC-1", "AC-2", "AC-3"]))
    assert m.validate_plan(p, CRITERIA) == []


def test_missing_coverage() -> None:
    errors = m.validate_plan(plan(task("T1", covers=["AC-1"])), CRITERIA)
    assert errors == [
        "AC-2 (logic) is not covered by any task",
        "AC-3 (ui) is not covered by any task",
    ]


def test_cycle() -> None:
    p = plan(task("T1", ["T3"], ["AC-1", "AC-2", "AC-3"]), task("T2", ["T1"]), task("T3", ["T2"]))
    errors = m.validate_plan(p, CRITERIA)
    assert len(errors) == 1 and errors[0].startswith("dependency cycle: ")
    assert set(errors[0].removeprefix("dependency cycle: ").split(" -> ")) == {"T1", "T2", "T3"}


def test_self_dependency_and_unknown_dependency() -> None:
    p = plan(task("T1", ["T1", "T9"], ["AC-1", "AC-2", "AC-3"]))
    errors = m.validate_plan(p, CRITERIA)
    assert "T1 depends on itself" in errors
    assert "T1 depends on T9, which is not a task in this plan" in errors


def test_duplicate_ids() -> None:
    p = plan(task("T1", covers=["AC-1", "AC-2", "AC-3"]), task("T1"))
    assert "duplicate task ids: T1" in m.validate_plan(p, CRITERIA)


def test_covers_must_exist_in_acceptance() -> None:
    p = plan(task("T1", covers=["AC-1", "AC-2", "AC-3", "AC-9"]), task("T2", covers=["AC-0"]))
    assert m.validate_plan(p, CRITERIA) == [
        "T1 covers AC-9, not in acceptance.json",
        "T2 covers AC-0, not in acceptance.json",
    ]
    ac0 = m.AcceptanceCriterion(
        id="AC-0", statement="s", type="non_functional", source_quote=None, how_to_verify="v"
    )
    assert m.validate_plan(p, [*CRITERIA, ac0]) == ["T1 covers AC-9, not in acceptance.json"]


@pytest.mark.parametrize("kind", ["fix", "merge_fix"])
def test_planner_may_not_create_fix_or_merge_fix_tasks(kind: str) -> None:
    p = plan(task("T1", covers=["AC-1", "AC-2", "AC-3"], kind=kind))
    assert m.validate_plan(p, CRITERIA) == [f"T1: the planner may not create tasks of kind '{kind}'"]


@pytest.mark.parametrize("count", [0, 13])
def test_task_count_bounds(count: int) -> None:
    tasks = [task(f"T{i}", covers=["AC-1", "AC-2", "AC-3"]) for i in range(1, count + 1)]
    errors = m.validate_plan(plan(*tasks), CRITERIA)
    assert f"plan must have 1 to 12 tasks, it has {count}" in errors


def test_twelve_tasks_allowed() -> None:
    tasks = [task(f"T{i}", covers=["AC-1", "AC-2", "AC-3"]) for i in range(1, 13)]
    assert m.validate_plan(plan(*tasks), CRITERIA) == []


def test_contract_rule_transitive_dependency_is_enough() -> None:
    p = plan(
        task("T1", kind="contract"),
        task("T2", ["T1"], ["AC-1"]),
        task("T3", ["T2"], ["AC-2", "AC-3"]),
    )
    assert m.validate_plan(p, CRITERIA) == []


def test_contract_rule_violation() -> None:
    p = plan(task("T1", kind="contract"), task("T2", ["T1"], ["AC-1"]), task("T3", covers=["AC-2", "AC-3"]))
    assert m.validate_plan(p, CRITERIA) == ["T3 must depend on contract task T1"]


@pytest.mark.parametrize(
    "check",
    ["build", "test", "lint", "test_single:src/a.test.ts", "test_single:tests/test_x.py::test_a[1-2]",
     "test_single:@scope/ui/a.test.ts", "test_single:com.acme.FooTest#bar,baz", "test_single:a=b"],
)
def test_valid_checks(check: str) -> None:
    task("T1", check=check)


@pytest.mark.parametrize(
    "check",
    ["", "npm test", "test_single:", "test_single: x", "build && rm -rf /", "test_single:a.ts; rm -rf /",
     "test_single:$(id)", "test_single:`id`", "test_single:a.ts b.ts", "test_single:a|sh", "test_single:a\nb",
     "build\n"],
)
def test_invalid_checks(check: str) -> None:
    with pytest.raises(ValidationError):
        task("T1", check=check)


def test_misnamed_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="depends"):
        m.Task.model_validate(
            {"id": "T1", "title": "t", "kind": "feature", "description": "d", "check": "test", "depends": ["T0"]}
        )


# --- fix tasks (§11.7 step 7) ---------------------------------------------

EXISTING = [task("T1"), task("T2", ["T1"]), task("T3", ["T2"])]


def fix(task_id: str, deps: list[str] | None = None, kind: str = "fix") -> m.Task:
    return task(task_id, deps, kind=kind)


def test_valid_fix_tasks() -> None:
    assert m.validate_fix_tasks([fix("T4"), fix("T5", ["T4"])], EXISTING) == []


def test_no_fix_tasks_is_allowed() -> None:
    assert m.validate_fix_tasks([], EXISTING) == []


def test_fix_ids_must_continue() -> None:
    errors = m.validate_fix_tasks([fix("T5")], EXISTING)
    assert errors == ["fix task ids must continue from T3: expected ['T4'], got ['T5']"]


def test_fix_ids_continue_from_highest_number() -> None:
    existing = [task("T1"), task("T10")]
    assert m.validate_fix_tasks([fix("T11")], existing) == []


def test_fix_kind_required() -> None:
    assert m.validate_fix_tasks([fix("T4", kind="feature")], EXISTING) == ["T4 must have kind 'fix', not 'feature'"]


def test_fix_may_only_depend_on_new_fix_tasks() -> None:
    errors = m.validate_fix_tasks([fix("T4", ["T2"])], EXISTING)
    assert errors == ["T4 depends on T2, which is not a new fix task"]


def test_fix_cycle() -> None:
    errors = m.validate_fix_tasks([fix("T4", ["T5"]), fix("T5", ["T4"])], EXISTING)
    assert any(e.startswith("dependency cycle") for e in errors)


def test_at_most_six_fix_tasks_per_cycle() -> None:
    new = [fix(f"T{i}") for i in range(4, 11)]
    assert "at most 6 fix tasks per cycle, got 7" in m.validate_fix_tasks(new, EXISTING)


def test_at_most_twenty_tasks_in_total() -> None:
    existing = [task(f"T{i}") for i in range(1, 17)]
    new = [fix(f"T{i}") for i in range(17, 22)]
    assert "at most 20 tasks in total, this would make 21" in m.validate_fix_tasks(new, existing)


def test_replan_after_change_request_numbers_from_first_id_and_relaxes_coverage() -> None:
    p = plan(task("T4", covers=["AC-1"]), task("T5", deps=["T4"]))
    assert m.validate_plan(p, CRITERIA, first_id=4, require_coverage=False) == []
    errors = m.validate_plan(plan(task("T2")), CRITERIA, first_id=4, require_coverage=False)
    assert any("number new tasks from T4" in e for e in errors)
    # with coverage required, the uncovered criteria are still reported
    assert any("not covered" in e for e in m.validate_plan(p, CRITERIA, first_id=4))
