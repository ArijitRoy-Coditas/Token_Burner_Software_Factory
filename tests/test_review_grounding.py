"""§23.51 grounded review: a blocking issue stays blocking only when its quote is in
the file, on lines this task added, and (from round 2) was raised before or sits in
code changed since the last review. Cases from live run 20261212-123251 (Mini HRMS T2)."""

import subprocess
from pathlib import Path

from factory.models import DependencyDecision, Review, ReviewIssue
from factory.stations import reviewer as r


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


AUTH_BASE = "export const pool = makePool();\n"
AUTH_TASK = (
    AUTH_BASE
    + "export async function initDatabase() {\n"
    + "  try {\n"
    + "    await seed();\n"
    + "  } catch (error) {\n"
    + "    throw new Error(`Failed to initialize database: ${(error as Error).message}`);\n"
    + "  }\n"
    + "}\n"
    + "const adminPassword = await hashPassword(generateSecurePassword());\n"
)


def make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "src").mkdir()
    (repo / "src" / "auth.ts").write_text(AUTH_BASE)
    (repo / "untouched.ts").write_text("const x = 1;\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src" / "auth.ts").write_text(AUTH_TASK)
    git(repo, "commit", "-qam", "task")
    return repo, base


def blocking(**kw) -> ReviewIssue:
    return ReviewIssue(severity="blocking", file=kw.pop("file", "src/auth.ts"), message=kw.pop("message", "bad"), **kw)


def focus(repo: Path, base: str, issues: list[ReviewIssue], previous: r.PreviousReview | None = None,
          deps: list[DependencyDecision] | None = None) -> Review:
    review = Review(verdict="changes", issues=issues, dependency_decisions=deps or [])
    ev = r.gather_evidence(repo, base, {}, previous, review)
    assert ev is not None
    return r.focus_review(review, r.changed_files(repo, base, {}), evidence=ev)


def test_invented_code_is_not_blocking(tmp_path: Path) -> None:
    # Review 4 of the live run: "references `e`, causing a ReferenceError" on correct code.
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(
        line=223, message="the template literal references `e`, causing a ReferenceError",
        quote="throw new Error(`Failed to initialize database: ${(e as Error).message}`);")])
    assert out.verdict == "approve"
    assert out.issues[0].severity == "minor"
    assert out.issues[0].message.startswith("[not verified: the quoted code is not in src/auth.ts]")


def test_quoted_real_bug_stays_blocking_and_line_is_corrected(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(
        line=240, message="tests log in with admin123 but the seed hashes a random password",
        quote="+const adminPassword = await hashPassword(generateSecurePassword());",
        failure="npm test on an empty database → login test gets 401")])
    assert out.verdict == "changes"
    assert (out.issues[0].severity, out.issues[0].line) == ("blocking", 9)


def test_whitespace_and_truncated_quote_still_match(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(quote="  }  catch (error)   {")])
    assert out.verdict == "changes"


def test_issue_without_quote_is_not_blocking(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(message="could cause race conditions")])
    assert out.verdict == "approve"
    assert "no quote" in out.issues[0].message


def test_quote_on_code_from_earlier_task_is_not_blocking(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(quote="export const pool = makePool();")])
    assert out.verdict == "approve"
    assert "not part of this task's change" in out.issues[0].message


def test_path_outside_worktree_is_not_blocking(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    (tmp_path / "secret.ts").write_text("const adminPassword = 1;\n")
    out = focus(repo, base, [blocking(file="src/../../secret.ts", quote="const adminPassword")])
    assert out.issues[0].severity == "minor"


def test_rejected_dependency_stays_blocking_without_quote(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [blocking(message="remove left-pad: String.padStart does this")],
                deps=[DependencyDecision(name="left-pad", approved=False)])
    assert out.verdict == "changes"
    assert out.issues[0].severity == "blocking"


def round_two(tmp_path: Path) -> tuple[Path, str, r.PreviousReview]:
    repo, base = make_repo(tmp_path)
    head1 = git(repo, "rev-parse", "HEAD")
    prev = Review(verdict="changes", issues=[blocking(
        quote="const adminPassword = await hashPassword(generateSecurePassword());")])
    (repo / "src" / "auth.ts").write_text(AUTH_TASK + "const managerPassword = await hashPassword('manager123');\n")
    git(repo, "commit", "-qam", "builder run 2")
    return repo, base, r.PreviousReview(review=prev, head=head1)


def test_round_two_new_issue_on_unchanged_code_is_not_blocking(tmp_path: Path) -> None:
    repo, base, prev = round_two(tmp_path)
    out = focus(repo, base, [blocking(quote="} catch (error) {")], previous=prev)
    assert out.verdict == "approve"
    assert "did not change since the last review" in out.issues[0].message


def test_round_two_unfixed_issue_and_new_code_stay_blocking(tmp_path: Path) -> None:
    repo, base, prev = round_two(tmp_path)
    out = focus(repo, base, [
        blocking(message="still random", quote="const adminPassword = await hashPassword(generateSecurePassword());"),
        blocking(message="new line", quote="const managerPassword = await hashPassword('manager123');"),
    ], previous=prev)
    assert [i.severity for i in out.issues] == ["blocking", "blocking"]


def test_previous_review_reads_head_sidecar(tmp_path: Path) -> None:
    from factory.runstore import RunStore

    store = RunStore(tmp_path / "home", "20261212-000000-review-aaaa")
    store.task_dir("T1").mkdir(parents=True)
    store.review_json("T1", 1).write_text(Review(verdict="changes", issues=[blocking(quote="x = 1")]).model_dump_json())
    r.review_head_path(store, "T1", 1).write_text("abc123\n")
    prev = r.previous_review(store, "T1", 2)
    assert prev is not None and prev.head == "abc123"
    assert r.previous_review(store, "T1", 1) is None
    assert "quote: x = 1" in (r.previous_issues_text(prev.review) or "")


def test_quote_fragments() -> None:
    assert r.quote_fragments("+  const a = 1;\n}\n- return b;") == ["const a = 1;", "return b;"]
    assert r.quote_fragments("foo(a) … bar(b)") == ["foo(a)", "bar(b)"]
    assert r.quote_fragments("const xs = [...ys];") == ["const xs = [...ys];"]


def test_feedback_shows_quote_and_failure() -> None:
    review = Review(verdict="changes", issues=[blocking(line=3, quote="return a + b", failure="sub(2,1) → 3")])
    text = r.feedback_for_builder(review)
    assert "(code: return a + b)" in text and "(fails when: sub(2,1) → 3)" in text


# --- §23.52 priorities: only P0 blocks ------------------------------------------


def test_priority_decides_severity() -> None:
    p0 = ReviewIssue.model_validate({"priority": "p0", "message": "crash"})
    p1 = ReviewIssue.model_validate({"priority": "P1", "severity": "blocking", "message": "weak test"})
    p2 = ReviewIssue.model_validate({"priority": "P2", "message": "note"})
    old = ReviewIssue.model_validate({"severity": "blocking", "message": "no priority"})
    assert [(i.priority, i.severity) for i in (p0, p1, p2, old)] == [
        ("P0", "blocking"), ("P1", "minor"), ("P2", "minor"), (None, "blocking")]


def test_review_with_only_p1_and_p2_approves() -> None:
    review = Review.model_validate({"verdict": "approve", "issues": [
        {"priority": "P1", "message": "edge case"}, {"priority": "P2", "message": "naming"}]})
    assert review.verdict == "approve"


def test_feedback_lists_p1_as_non_blocking_and_skips_unverified(tmp_path: Path) -> None:
    repo, base = make_repo(tmp_path)
    out = focus(repo, base, [
        blocking(priority="P0", quote="} catch (error) {", message="real bug"),
        ReviewIssue(priority="P1", file="src/auth.ts", message="add a test for an empty password"),
        blocking(priority="P0", quote="made up line()", message="invented"),
    ])
    text = r.feedback_for_builder(out)
    assert "real bug" in text and "add a test for an empty password" in text
    assert "do not block the merge" in text and "invented" not in text
    assert out.issues[2].priority == "P2"
