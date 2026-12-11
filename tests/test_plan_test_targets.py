"""A task's named test must exist when that task runs (SPEC §23.32).

Live run 20261211-234650 (Todo): T1-T3 all checked tests/test_app.py, which only the
last task T4 created. T1 had to write the tests and the whole app to pass its own
check, T2 then changed nothing and failed, and T3/T4 were skipped."""

from factory.models import Plan, Task
from factory.stations.planner import check_test_targets


def _task(tid: str, files: list[str], deps: list[str], check: str, kind: str = "feature") -> Task:
    return Task(id=tid, title=f"task {tid}", kind=kind, description="d", files_hint=files, depends_on=deps,
                covers=["AC-1"], check=check, parallel_safe=False)


def test_a_check_on_a_test_file_a_later_task_creates_is_rejected() -> None:
    plan = Plan(tasks=[
        _task("T1", ["app.py"], [], "test_single:tests/test_app.py", kind="contract"),
        _task("T2", ["app.py"], ["T1"], "test_single:tests/test_app.py"),
        _task("T3", ["tests/test_app.py"], ["T2"], "test", kind="test"),
    ])
    errors = check_test_targets(plan, existing={"README.md"})
    assert [e.split(":")[0] for e in errors] == ["T1", "T2"]
    assert "only T3 creates it, after T1" in errors[0] and "files_hint" in errors[0]


def test_own_ancestor_and_existing_test_files_are_fine() -> None:
    plan = Plan(tasks=[
        _task("T1", ["app.py", "tests/test_app.py"], [], "test_single:tests/test_app.py::test_x"),
        _task("T2", ["app.py"], ["T1"], "test_single:tests/test_app.py"),
        _task("T3", ["calc.py"], [], "test_single:test_calc.py"),
        _task("T4", ["x.py"], [], "test"),
    ])
    assert check_test_targets(plan, existing={"test_calc.py"}) == []


def test_a_test_file_nobody_creates_is_named() -> None:
    plan = Plan(tasks=[_task("T1", ["app.py"], [], "test_single:tests/test_missing.py")])
    assert "no task creates it" in check_test_targets(plan, existing=set())[0]


def test_a_task_an_earlier_task_already_did_is_done_not_failed(tmp_path) -> None:
    """Live run 20261211-234650: T2 changed nothing because T1 had built it, and T2 failed.
    Now an unchanged task whose check passes on the current code is done (§23.32)."""
    from factory.events import read_events

    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_already_done")
    assert outcome == "done"
    t1, t2 = store.load_state().tasks
    assert (t1.status, t1.commit is not None) == ("merged", True)
    assert (t2.status, t2.commit, t2.builder_runs) == ("merged", None, 1)
    assert t2.reason.startswith("already done by earlier work")
    assert store.load_state().commits == 1
    assert not any(e.type == "merge" and e.task == "T2" for e in read_events(store.events_jsonl))
    assert "T2" in store.decisions_md.read_text() and "nothing to merge" in store.decisions_md.read_text()
