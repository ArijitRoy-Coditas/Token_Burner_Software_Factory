from factory.models import Commands, Plan
from factory.stations.planner import check_known_commands


def _plan(check):
    return Plan.model_validate({"tasks": [
        {"id": "T1", "title": "Feature", "kind": "feature", "description": "Change app.py",
         "files_hint": ["app.py"], "check": check},
    ]})


def test_existing_repo_requires_a_real_check():
    commands = Commands(runner="pytest", test="pytest -q", test_single="pytest -q {path}")
    assert check_known_commands(_plan("build"), commands)
    assert not check_known_commands(_plan("test"), commands)
    assert not check_known_commands(_plan("test_single:test_app.py"), commands)
    assert check_known_commands(_plan("test_single:test_app.py"), Commands(runner="generic"))


def test_new_project_can_bootstrap_its_check():
    assert not check_known_commands(_plan("test"), Commands(runner="generic", new_project=True))


def test_single_check_rejects_application_module_before_builder_work():
    commands = Commands(runner="pytest", test="pytest -q", test_single="pytest -q {path}")
    assert "not a recognized pytest test file" in check_known_commands(_plan("test_single:app.py"), commands)[0]
    assert not check_known_commands(_plan("test_single:tests/test_app.py::test_run"), commands)


def test_planner_rejects_standalone_run_tests_only_task():
    p = _plan("test")
    p.tasks[0].kind = "test"
    p.tasks[0].files_hint = []
    commands = Commands(runner="pytest", test="pytest -q")
    assert "Omit check-only tasks" in check_known_commands(p, commands)[0]
    p.tasks[0].files_hint = ["test_app.py"]
    assert not check_known_commands(p, commands)


def test_normalize_broken_narrow_check_and_fold_terminal_verification_into_full_suite():
    from factory.models import Task
    from factory.stations.planner import normalize_plan_checks

    p = _plan("test_single:app.py")
    p.tasks[0].covers = ["AC-1"]
    p.tasks.extend([
        Task(id="T2", title="Add tests", kind="test", description="Write test file", check="test_single:test_app.py",
             files_hint=["test_app.py"], depends_on=["T1"], covers=["AC-2"]),
        Task(id="T3", title="Verify old tests", kind="test", description="Run the tests", check="test",
             depends_on=["T1", "T2"], covers=["AC-3"]),
    ])
    commands = Commands(runner="pytest", test="pytest -q", test_single="pytest -q {path}")
    assert len(normalize_plan_checks(p, commands)) == 3
    assert [t.id for t in p.tasks] == ["T1"]
    assert p.tasks[0].check == "test"
    assert p.tasks[0].covers == ["AC-1", "AC-2", "AC-3"] and not p.tasks[0].depends_on
    assert p.tasks[0].files_hint == ["app.py", "test_app.py"]
    assert not check_known_commands(p, commands)


def test_feature_can_require_the_full_suite_after_adding_its_later_test_file():
    from factory.models import Task
    from factory.stations.planner import normalize_plan_checks

    p = _plan("test_single:test_app.py")
    p.tasks.append(Task(id="T2", title="Add test", kind="test", description="Add behavior coverage",
                        check="test", files_hint=["test_app.py"], depends_on=["T1"]))
    assert len(normalize_plan_checks(p, Commands(runner="pytest", test="pytest -q"))) == 1
    assert len(p.tasks) == 1 and p.tasks[0].check == "test"
    assert p.tasks[0].files_hint == ["app.py", "test_app.py"]
