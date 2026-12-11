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
