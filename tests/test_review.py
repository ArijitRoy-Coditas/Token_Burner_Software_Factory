from typing import Any

import pytest
from pydantic import ValidationError

from factory import models as m

BLOCKING = {"severity": "blocking", "file": "src/api/plans.ts", "line": 12, "rule": "AGENTS.md: validate inputs", "message": "Query param not validated"}
MINOR = {"severity": "minor", "message": "name could be clearer"}


def review(verdict: str, issues: list[dict[str, Any]], decisions: list[dict[str, Any]] | None = None) -> m.Review:
    return m.Review.model_validate({"verdict": verdict, "issues": issues, "dependency_decisions": decisions or []})


def test_spec_example_is_valid() -> None:
    r = review("changes", [BLOCKING], [{"name": "zod", "approved": True, "reason": "already used elsewhere"}])
    assert r.verdict == "changes"


def test_changes_requires_a_blocking_issue() -> None:
    with pytest.raises(ValidationError, match="requires at least one blocking issue"):
        review("changes", [MINOR])


def test_approve_must_have_no_blocking_issue() -> None:
    with pytest.raises(ValidationError, match="must have no blocking issues"):
        review("approve", [BLOCKING])


def test_approve_with_minor_issues_is_valid() -> None:
    assert review("approve", [MINOR]).verdict == "approve"


def test_rejected_dependency_requires_changes_verdict() -> None:
    with pytest.raises(ValidationError, match="verdict must be 'changes'"):
        review("approve", [], [{"name": "left-pad", "approved": False}])


def test_rejected_dependency_needs_blocking_issue_naming_it() -> None:
    with pytest.raises(ValidationError, match="needs a blocking issue naming it"):
        review("changes", [BLOCKING], [{"name": "left-pad", "approved": False}])
    ok = {"severity": "blocking", "message": "Remove Left-Pad: use String.padStart"}
    assert review("changes", [ok], [{"name": "left-pad", "approved": False}])


@pytest.mark.parametrize(
    "message",
    ["rename the zodiac helper", "use zod-mini instead", "drop @types/zod", "see zod.js docs", "lazod"],
)
def test_rejected_dependency_is_not_matched_by_substring(message: str) -> None:
    issue = {"severity": "blocking", "message": message}
    with pytest.raises(ValidationError, match="needs a blocking issue naming it"):
        review("changes", [issue], [{"name": "zod", "approved": False}])


@pytest.mark.parametrize(
    ("name", "message"),
    [("zod", "Remove zod."), ("zod", "ZOD is not needed"), ("zod", "remove (zod), use yup"),
     ("@scope/pkg", "remove @scope/pkg: unused"), ("left-pad", "left-pad, again")],
)
def test_rejected_dependency_matched_as_whole_word(name: str, message: str) -> None:
    issue = {"severity": "blocking", "message": message}
    assert review("changes", [issue], [{"name": name, "approved": False}])


def test_every_installed_dependency_needs_a_decision() -> None:
    r = review("approve", [], [{"name": "zod", "approved": True}])
    assert m.check_dependency_decisions(r, ["zod"]) == []
    assert m.check_dependency_decisions(r, ["zod", "dayjs"]) == [
        "dependency_decisions must include installed dependency 'dayjs'"
    ]


def test_review_output_is_review() -> None:
    assert m.ROLE_OUTPUT_MODELS["reviewer"] is m.Review
