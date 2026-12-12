"""QA for a command-line tool (SPEC §23.43, live run 20261212-081736 on
lumen482/sysguard#80): the delivered code was right, but QA could only start an
HTTP app or call a function and see its repr, so it never saw the --help text
and failed the run. run_command runs the project's own CLI; criteria about the
change itself (files touched, test-first) are left to the gates and review."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import bugs as bugbook
from factory.models import BugBook, QAEvidence, QAReport, QAVerdict
from factory.stations.qa import qa_row
from factory.tools import qa as qa_tool
from factory.tools.qa import QASession, QAToolError

CLI = '''import argparse, sys

DEFAULT_WARN = 20


def build_parser():
    p = argparse.ArgumentParser(prog="tool")
    p.add_argument("--warn", type=float, help=f"warn below this %% (finite 0 < N <= 100; default {DEFAULT_WARN})")
    p.add_argument("--fail", action="store_true", help="exit 1")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    data = sys.stdin.read() if not sys.stdin.isatty() else ""
    print(f"warn={a.warn} stdin={data.strip()}")
    return 1 if a.fail else 0
'''


@pytest.fixture()
def session(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "tool").mkdir(parents=True)
    (repo / "tool" / "__init__.py").write_text("")
    (repo / "tool" / "cli.py").write_text(CLI)
    (repo / "tool" / "__main__.py").write_text("import sys\nfrom tool.cli import main\nsys.exit(main())\n")
    (repo / "run.py").write_text("print('hello from run.py')\n")
    (repo / "untracked.py").write_text("print('not part of the project')\n")
    env = {"PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
           "PYTHONPATH": str(repo)}
    tracked = frozenset({"tool/__init__.py", "tool/cli.py", "tool/__main__.py", "run.py"})
    s = QASession(workdir=repo, env=env, project_files=tracked)
    yield s
    s.stop()


def _ctx(session: QASession) -> SimpleNamespace:
    return SimpleNamespace(qa=session)


def _run(session: QASession, command: str, **extra: object) -> str:
    return qa_tool.run_command(_ctx(session), {"criterion": "AC-1", "expect": "x", "command": command, **extra})


def test_help_text_is_shown_and_recorded(session) -> None:
    out = _run(session, "python -m tool --help")
    assert out.startswith("E1: python -m tool --help -> exit 0")
    assert "finite 0 < N <= 100; default 20" in out
    ev = session.evidence[0]
    assert ev.action == "run_command" and ev.criterion == "AC-1" and "default 20" in ev.output


def test_exit_code_stdin_and_a_project_script(session) -> None:
    failed = _run(session, "python3 -m tool --fail --warn 5", stdin="piped text")
    assert "exit 1" in failed and "warn=5.0 stdin=piped text" in failed
    assert "(stdin given)" in session.evidence[0].request
    assert "hello from run.py" in _run(session, "python run.py")


@pytest.mark.parametrize("command", [
    "python -c 'import os; print(os.listdir())'",  # arbitrary code
    "python -m pytest -q",  # not the project's module
    "python -m os",
    "python untracked.py",  # a file outside the tracked project
    "python /etc/passwd.py",
    "python run.py ../secret.txt",  # path out of the worktree
    "python run.py /etc/hosts",
    "bash -c ls",
    "node run.py",
    "python",
    "python -I run.py",
])
def test_only_the_projects_own_program_may_run(session, command) -> None:
    with pytest.raises(QAToolError):
        _run(session, command)
    assert session.evidence == []


def test_an_intent_is_required_first(session) -> None:
    with pytest.raises(QAToolError, match="criterion"):
        qa_tool.run_command(_ctx(session), {"expect": "x", "command": "python -m tool --help"})


# --- criteria about the change, not behaviour ----------------------------------------

REQUIRED = ["AC-1", "AC-2", "AC-3", "AC-5"]
# the criteria of live run 20261212-084950 on sysguard#80
STATEMENTS = {
    "AC-1": "Test asserts the six default substrings appear in build_parser().format_help() and fails on current main",
    "AC-2": "Each of the six threshold help strings contains both its domain and its default",
    "AC-3": "Implementation changes only help= strings; no defaults, validation, or evaluator logic is modified.",
    "AC-5": "Existing domain test from #61 remains green and JSON schema version stays 1.",
}
CHANGE = "about the change, not behaviour"


def _report(*verdicts: tuple[str, str, str], status: str = "done") -> QAReport:
    evidence = [QAEvidence(id=f"E{i}", action="run_command", criterion=ac, expect="x",
                           request="python -m tool --help", output="exit 0\nstdout:\ndefault 20")
                for i, (ac, verdict, _) in enumerate(verdicts, start=1) if verdict == "pass"]
    results = [QAVerdict(id=ac, verdict=verdict, expected="x", reason=reason,  # type: ignore[arg-type]
                         evidence=[e.id for e in evidence if e.criterion == ac])
               for ac, verdict, reason in verdicts]
    return QAReport(cycle=1, results=results, evidence=evidence, status=status)  # type: ignore[arg-type]


def test_change_criteria_are_left_to_the_gates_when_behaviour_was_checked() -> None:
    """Run 20261212-084950: QA passed AC-2 from --help and marked AC-1, AC-3 and AC-5
    about the change; the old "at least as many passes" rule failed the run."""
    report = _report(("AC-1", "not_testable", CHANGE), ("AC-2", "pass", ""),
                     ("AC-3", "not_testable", CHANGE), ("AC-5", "not_testable", CHANGE))
    assert report.left_to_gates(REQUIRED, STATEMENTS) == {"AC-1", "AC-3", "AC-5"}
    row = qa_row(report, REQUIRED, statements=STATEMENTS)
    assert row.passed and "left to test gates and review" in (row.output_tail or "")
    book = BugBook()
    bugbook.sync_from_qa(book, report, STATEMENTS, REQUIRED, 2)
    assert book.bugs == []


@pytest.mark.parametrize("verdicts", [
    # a behaviour criterion called "about the change": its statement says nothing of tests or code
    (("AC-2", "not_testable", CHANGE), ("AC-1", "pass", ""), ("AC-3", "pass", ""), ("AC-5", "pass", "")),
    # untestable for another reason: still a failure
    (("AC-1", "not_testable", "could not start the app"), ("AC-2", "pass", ""), ("AC-3", "pass", ""),
     ("AC-5", "pass", "")),
    # nothing passed at all: QA never used the software
    (("AC-1", "not_testable", CHANGE), ("AC-2", "fail", ""), ("AC-3", "not_testable", CHANGE),
     ("AC-5", "not_testable", CHANGE)),
])
def test_untestable_is_not_a_free_pass(verdicts) -> None:
    report = _report(*verdicts)
    assert "AC-2" not in report.left_to_gates(REQUIRED, STATEMENTS)
    assert not qa_row(report, REQUIRED, statements=STATEMENTS).passed


def test_without_statements_nothing_is_left_to_the_gates() -> None:
    report = _report(("AC-1", "not_testable", CHANGE), ("AC-2", "pass", ""))
    assert report.left_to_gates(REQUIRED, {}) == set()
    assert not qa_row(report, REQUIRED).passed


def test_an_unfinished_pass_leaves_nothing_to_the_gates() -> None:
    report = _report(("AC-1", "not_testable", CHANGE), ("AC-2", "pass", ""), status="invalid")
    assert report.left_to_gates(REQUIRED, STATEMENTS) == set()


@pytest.mark.parametrize("command", ["python -m pytest -q", "python -m unittest", "python tests/test_x.py",
                                     "python -m coverage run"])
def test_running_tests_is_refused_with_what_to_do_instead(session, command) -> None:
    with pytest.raises(QAToolError, match="about the change, not behaviour"):
        _run(session, command)


def test_verdict_turn_shows_a_long_help_page_once_and_whole() -> None:
    """Run 20261212-084024: the 240-char evidence lines cut a 2,477-char --help page
    at its usage line, so the verdict turn marked every criterion not_testable."""
    from factory.stations.qa import verdicts_kickoff

    page = "usage: tool [-h]\n" + "x" * 2000 + "\n  --warn WARN  warn below (finite 0 < N <= 100; default 20)\n"
    evidence = [QAEvidence(id=f"E{i}", action="run_command", criterion=f"AC-{i}", expect="default shown",
                           request="python -m tool --help", output="exit 0\nstdout:\n" + page) for i in range(1, 8)]
    turn = verdicts_kickoff(evidence)
    assert turn.count("finite 0 < N <= 100; default 20") == 1
    assert "E7 [AC-7] expected: default shown | python -m tool --help -> same output as E1" in turn
