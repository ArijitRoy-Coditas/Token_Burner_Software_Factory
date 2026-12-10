"""edit_file 0 / 1 / 2 match behaviour (SPEC §8.4, §21 test_edit.py)."""

from pathlib import Path

from factory.engines.base import AgentJob
from factory.tools.context import ToolContext
from factory.tools.edit import edit_file


def make_ctx(tmp_path: Path, *, write: bool = True) -> ToolContext:
    job = AgentJob(
        role="builder", run_id="r", task_id="T1", model="m", system_prompt="s", user_prompt="u",
        workdir=tmp_path, write_base=tmp_path if write else None,
        tools=["edit_file", "finish"], max_steps=5, output_model=None, output_path=None,
    )
    return ToolContext(job=job)


def test_edit_one_match_replaces(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    ctx = make_ctx(tmp_path)
    out = edit_file(ctx, {"path": "a.py", "search": "x = 1", "replace": "x = 42"})
    assert "1 replacement" in out
    assert (tmp_path / "a.py").read_text() == "x = 42\ny = 2\n"


def test_edit_zero_matches_errors_with_candidates(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("value = 1\nvalue = 2\n")
    ctx = make_ctx(tmp_path)
    out = edit_file(ctx, {"path": "a.py", "search": "valeu = 1", "replace": "x"})
    assert out.startswith("error: 'search' not found")
    assert "Closest lines" in out and "value = 1" in out
    assert (tmp_path / "a.py").read_text() == "value = 1\nvalue = 2\n"  # unchanged


def test_edit_two_matches_errors(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("dup\ndup\n")
    ctx = make_ctx(tmp_path)
    out = edit_file(ctx, {"path": "a.py", "search": "dup", "replace": "x"})
    assert "matches 2 times" in out
    assert (tmp_path / "a.py").read_text() == "dup\ndup\n"  # unchanged


def test_edit_missing_file(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    out = edit_file(ctx, {"path": "nope.py", "search": "x", "replace": "y"})
    assert "does not exist" in out


def test_edit_cannot_touch_git(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n")
    ctx = make_ctx(tmp_path)
    import pytest

    from factory.sandbox.paths import Denied

    with pytest.raises(Denied, match=".git"):
        edit_file(ctx, {"path": ".git/config", "search": "core", "replace": "evil"})
