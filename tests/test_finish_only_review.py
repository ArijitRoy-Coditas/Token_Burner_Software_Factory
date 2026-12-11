"""Finish-only jobs never suggest tools they do not have (SPEC §23.27).

Live run 20261211-211020: the inline Reviewer was told to "use your tools" and
shown read_file limits, called read_file, was denied, and blocked a correct
slugify.py as "not found". These tests pin the four guards against that."""

from pathlib import Path

from factory.engines.base import AgentJob
from factory.engines.prompts import FINISH_ONLY_NOTICE, append_common_blocks, tool_reminder
from factory.llm.client import ToolCall
from factory.models import Review, ReviewIssue
from factory.stations.agents import FINISH_ONLY_KICKOFF, KICKOFF
from factory.stations.reviewer import check_grounded_in_patch, patch_files
from factory.tools.context import ToolContext
from factory.tools.registry import Registry, tools_for_role

from tests.e2e_helpers import run_scenario

PATCH = (
    "diff --git a/slugify.py b/slugify.py\nnew file mode 100644\n--- /dev/null\n+++ b/slugify.py\n"
    "@@ -0,0 +1,2 @@\n+def slugify(text):\n+    return text\n"
    "diff --git a/tests/test_slugify.py b/tests/test_slugify.py\n--- a/tests/test_slugify.py\n"
    "+++ b/tests/test_slugify.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
)


def _blocking(message: str, file: str | None = None) -> Review:
    return Review(verdict="changes", issues=[ReviewIssue(severity="blocking", file=file, message=message)])


def _ctx(tmp_path: Path, tools: list[str]) -> ToolContext:
    job = AgentJob(role="reviewer", run_id="r", task_id="T1", model="m", system_prompt="s", user_prompt="u",
                   workdir=tmp_path, write_base=None, tools=tools, max_steps=5, output_model=Review,
                   output_path=None)
    return ToolContext(job=job, env={"PATH": "/usr/bin:/bin"})


def test_finish_only_tool_reminder_names_no_repository_tools() -> None:
    assert tool_reminder(["finish"]) == FINISH_ONLY_NOTICE
    assert "read_file returns" not in FINISH_ONLY_NOTICE and "no repository tools" in FINISH_ONLY_NOTICE
    out = append_common_blocks("You are the reviewer.", ["finish"])
    assert "read_file" not in out
    # Roles with tools keep the limits line.
    assert "read_file returns at most 400" in tool_reminder(["read_file", "finish"])


def test_denial_in_a_finish_only_job_says_the_file_is_not_missing(tmp_path: Path) -> None:
    outcome = Registry().execute(ToolCall("c", "read_file", '{"path": "slugify.py"}'), _ctx(tmp_path, ["finish"]))
    assert outcome.denied
    assert "not available to role 'reviewer' in this job" in outcome.content
    assert "does not mean a file is missing" in outcome.content
    # A normal job's denial is unchanged.
    normal = Registry().execute(ToolCall("c", "write_file", '{"path": "x", "content": "y"}'),
                                _ctx(tmp_path, tools_for_role("reviewer")))
    assert normal.denied and "does not mean a file is missing" not in normal.content


def test_patch_files_lists_added_and_edited_paths() -> None:
    assert patch_files(PATCH) == {"slugify.py", "tests/test_slugify.py"}


def test_blocker_calling_a_patched_file_missing_is_sent_back() -> None:
    for review in (
        _blocking("The slugify.py file was not found in the repository.", "slugify.py"),
        _blocking("slugify.py does not exist in the working directory."),
        _blocking("The test file test_slugify.py is missing.", "tests/test_slugify.py"),
        _blocking("Module slugify.py is missing from the branch."),
    ):
        errors = check_grounded_in_patch(review, PATCH)
        assert len(errors) == 1 and "exists in the task branch" in errors[0], review


def test_grounded_blockers_and_other_files_are_left_alone() -> None:
    for review in (
        _blocking("slugify.py is missing error handling for None input.", "slugify.py"),
        _blocking("Missing tests for the empty-string case.", "tests/test_slugify.py"),
        _blocking("README.md was not found; the task requires documenting slugify.", "README.md"),
        Review(verdict="approve", issues=[ReviewIssue(severity="minor", file="slugify.py",
                                                     message="slugify.py not found in docs index")]),
    ):
        assert check_grounded_in_patch(review, PATCH) == [], review


def test_inline_reviewer_gets_finish_only_prompt_and_kickoff(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_review", roles={"reviewer": {"inline_small_diff": True}})
    assert outcome == "done"
    first = store.transcript("reviewer", "T1", 1).read_text()
    assert FINISH_ONLY_KICKOFF.replace('"', '\\"') in first or FINISH_ONLY_KICKOFF in first
    assert KICKOFF not in first
    assert "read_file returns at most" not in first
    assert "never report a file in the patch as missing" in first


def test_tool_reviewer_keeps_the_normal_kickoff(tmp_path: Path) -> None:
    outcome, store, _ = run_scenario(tmp_path, "e2e_review")
    assert outcome == "done"
    first = store.transcript("reviewer", "T1", 1).read_text()
    assert KICKOFF in first and FINISH_ONLY_KICKOFF not in first
