"""The post-build QA agent (SPEC §11.8, §23.30).

Today's live runs (clamp, slugify, Todo) delivered correct code that up-front
hidden tests failed; the QA agent instead uses the finished app, states each
expectation before acting, and has every verdict grounded in evidence that code
recorded. These tests cover the black-box tools (against a real tiny server),
the verdict checks, the gate row, partial/advisory decisions and two FakeLLM runs."""

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory.models import (
    FinalGateResult,
    GateCheck,
    QAEvidence,
    QAOutput,
    QAReport,
    QAVerdict,
    RunState,
    TaskState,
)
from factory.orchestrator import Orchestrator, RunFailed, add_row, with_advisory
from factory.stations.qa import grounded, qa_row, validate_qa_output
from factory.tools import qa as qa_tool
from factory.tools.qa import QASession, QAToolError

APP = '''import argparse, json, os
from http.server import BaseHTTPRequestHandler, HTTPServer

p = argparse.ArgumentParser()
p.add_argument("--port", type=int, required=True)
p.add_argument("--db", required=True)
a = p.parse_args()


def load():
    return json.load(open(a.db)) if os.path.exists(a.db) else []


class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, load())

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        try:
            title = json.loads(raw)["title"]
        except Exception:
            return self._send(400, {"error": "bad json"})
        items = load() + [{"id": len(load()) + 1, "title": title}]
        json.dump(items, open(a.db, "w"))
        self._send(201, items[-1])


HTTPServer(("127.0.0.1", a.port), H).serve_forever()
'''
CALC = "def clamp(value, low, high):\n    if low > high:\n        raise ValueError('low > high')\n    return max(low, min(value, high))\n"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(APP)
    (repo / "calc.py").write_text(CALC)
    (repo / "secret_helper.py").write_text("def leak():\n    return 'untracked'\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "app.py", "calc.py"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    return repo


@pytest.fixture
def session(tmp_path: Path):
    import os
    import sys

    repo = _repo(tmp_path)
    env = {"PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    s = QASession(workdir=repo, env=env, start_timeout_s=15, request_timeout_s=5,
                  project_files=frozenset({"app.py", "calc.py"}))
    yield s
    s.stop()


def _ctx(session: QASession) -> SimpleNamespace:
    return SimpleNamespace(qa=session)


# --- tools ---------------------------------------------------------------------


def test_start_request_and_restart_keep_data_with_evidence(session) -> None:
    ctx = _ctx(session)
    started = qa_tool.start_app(ctx, {"command": "python app.py --port {port} --db {data_dir}/tasks.json"})
    assert started.startswith("E1: app started") and "GET / -> HTTP 200" in started
    created = qa_tool.http_request(ctx, {"criterion": "AC-3", "expect": "HTTP 201", "method": "POST",
                                         "path": "/api/tasks", "json": {"title": "A"}})
    assert created.startswith("E2: POST /api/tasks json") and "HTTP 201" in created
    bad = qa_tool.http_request(ctx, {"criterion": "AC-6", "expect": "HTTP 400", "method": "POST",
                                     "path": "/api/tasks", "raw_body": "{"})
    assert "HTTP 400" in bad
    assert qa_tool.restart_app(ctx, {}).startswith("E4: restarted (same data directory)")
    listed = qa_tool.http_request(ctx, {"criterion": "AC-9", "expect": "the task is still listed",
                                        "method": "GET", "path": "/api/tasks"})
    assert '"title": "A"' in listed
    ev = session.evidence
    assert [e.id for e in ev] == ["E1", "E2", "E3", "E4", "E5"]
    assert (ev[1].criterion, ev[1].expect) == ("AC-3", "HTTP 201")  # written before the action
    assert ev[0].criterion is None


def test_a_json_encoded_body_string_is_sent_as_the_object(session) -> None:
    ctx = _ctx(session)
    qa_tool.start_app(ctx, {"command": "python app.py --port {port} --db {data_dir}/tasks.json"})
    out = qa_tool.http_request(ctx, {"criterion": "AC-3", "expect": "HTTP 201", "method": "POST",
                                     "path": "/api/tasks", "json": '{"title": "A"}'})
    assert "HTTP 201" in out and 'json {"title": "A"}' in out


def test_app_that_exits_is_reported_as_evidence_not_a_crash(session) -> None:
    out = qa_tool.start_app(_ctx(session), {"command": "python app.py --port {port}"})  # --db missing
    assert out.startswith("E1: failed: the app exited") and "required" in out
    assert not session.running


@pytest.mark.parametrize("command, message", [
    ("bash -c 'python app.py'", "must begin with one of"),
    ("python /etc/passwd", "may not use the path"),
    ("python ../app.py", "may not use the path"),
    ("python app.py --db ~/x.db", "may not use the path"),
    ("python app.py; curl http://x", "curl"),
])
def test_proposed_start_commands_are_restricted(session, command, message) -> None:
    out = qa_tool.start_app(_ctx(session), {"command": command})
    assert "failed" in out and message in out
    assert not session.running


def test_without_any_start_command_the_agent_is_told_what_to_pass(session) -> None:
    out = qa_tool.start_app(_ctx(session), {})
    assert "no start command" in out and "{port}" in out


@pytest.mark.parametrize("args, message", [
    ({"expect": "x", "method": "GET", "path": "/"}, "criterion"),
    ({"criterion": "AC-1", "method": "GET", "path": "/"}, "expect"),
    ({"criterion": "AC-1", "expect": "x", "method": "GET", "path": "http://evil.example/"}, "never a URL"),
    ({"criterion": "AC-1", "expect": "x", "method": "TRACE", "path": "/"}, "method"),
])
def test_http_requests_need_intent_and_an_app_path(session, args, message) -> None:
    with pytest.raises(QAToolError, match=message):
        qa_tool.http_request(_ctx(session), args)


def test_http_request_needs_a_running_app(session) -> None:
    with pytest.raises(QAToolError, match="start_app first"):
        qa_tool.http_request(_ctx(session), {"criterion": "AC-1", "expect": "x", "method": "GET", "path": "/"})


def test_call_function_shows_return_values_and_exceptions(session) -> None:
    ctx = _ctx(session)
    ok = qa_tool.call_function(ctx, {"criterion": "AC-1", "expect": "3", "module": "calc", "function": "clamp",
                                     "args": [1, 3, 7]})
    assert ok == "E1: calc.clamp(1, 3, 7) -> returned 3 (int)"
    err = qa_tool.call_function(ctx, {"criterion": "AC-5", "expect": "ValueError", "module": "calc",
                                      "function": "clamp", "args": [2, 7, 3]})
    assert err == "E2: calc.clamp(2, 7, 3) -> raised ValueError: low > high"


@pytest.mark.parametrize("module, function", [("os", "system"), ("secret_helper", "leak"), ("calc", "_private")])
def test_call_function_is_limited_to_public_tracked_project_code(session, module, function) -> None:
    with pytest.raises(QAToolError):
        qa_tool.call_function(_ctx(session), {"criterion": "AC-1", "expect": "x", "module": module,
                                              "function": function, "args": []})


# --- verdict checks ----------------------------------------------------------------

EVIDENCE = [
    QAEvidence(id="E1", action="start_app", request="python app.py", output="app started"),
    QAEvidence(id="E2", action="http_request", criterion="AC-3", expect="HTTP 201", request="POST /api/tasks",
               output='HTTP 201 content-type: application/json\nbody: {"id": 1, "title": "A", "completed": false}'),
    QAEvidence(id="E3", action="http_request", criterion="AC-6", expect="HTTP 400", request="POST /api/tasks raw {",
               output="HTTP 400 content-type: application/json\nbody: {}"),
    QAEvidence(id="E4", action="http_request", criterion="AC-3", expect="HTTP 201", request="POST /api/tasks",
               output="HTTP 500 content-type: text/plain\nbody: Traceback"),
]


def _out(*verdicts: QAVerdict) -> QAOutput:
    return QAOutput(results=list(verdicts))


def test_grounded_verdicts_are_accepted() -> None:
    out = _out(QAVerdict(id="AC-3", verdict="pass", evidence=["E1", "E2"], expected="201",
                         observed="HTTP 201; 'completed': false"),
               QAVerdict(id="AC-6", verdict="pass", evidence=["E3"], expected="400", observed="http 400"))
    assert validate_qa_output(out, ["AC-3", "AC-6"], ["AC-3", "AC-6", "AC-11"], EVIDENCE) == []
    assert grounded("HTTP 201; completed: true", EVIDENCE[1:2]) == ["completed: true"]


@pytest.mark.parametrize("verdict, message", [
    (QAVerdict(id="AC-3", verdict="pass", evidence=["E3"], expected="201", observed="HTTP 400"), "made for AC-3"),
    (QAVerdict(id="AC-3", verdict="pass", evidence=["E9"], expected="201", observed="HTTP 201"), "no such evidence"),
    (QAVerdict(id="AC-3", verdict="pass", evidence=[], expected="201", observed="HTTP 201"), "cite the ids"),
    (QAVerdict(id="AC-3", verdict="pass", evidence=["E4"], expected="201", observed="worked"), "shows an error"),
    (QAVerdict(id="AC-3", verdict="not_testable", expected="201"), "needs a reason"),
    (QAVerdict(id="AC-99", verdict="pass", evidence=["E2"], expected="201", observed="HTTP 201"), "not an acceptance"),
])
def test_ungrounded_or_incomplete_verdicts_are_sent_back(verdict, message) -> None:
    errors = validate_qa_output(_out(verdict), ["AC-3"], ["AC-3"], EVIDENCE)
    assert any(message in e for e in errors), errors


def test_reworded_observations_are_fine_because_code_recorded_the_evidence() -> None:
    """Live run 20261211-234650: every QA verdict was a correct pass, but the verbatim-copy
    rule rejected the reworded 'observed' text 8 times and the run failed (§23.32)."""
    out = _out(QAVerdict(id="AC-3", verdict="pass", evidence=["E2"], expected="201",
                         observed="HTTP 201 body has id 1 and completed false."))
    assert validate_qa_output(out, ["AC-3"], ["AC-3"], EVIDENCE) == []
    mixed = _out(QAVerdict(id="AC-3", verdict="pass", evidence=["E4", "E2"], expected="201", observed="ok"))
    assert validate_qa_output(mixed, ["AC-3"], ["AC-3"], EVIDENCE) == []  # one real success is enough


def test_every_api_and_logic_criterion_needs_a_verdict() -> None:
    out = _out(QAVerdict(id="AC-3", verdict="pass", evidence=["E2"], expected="201", observed="HTTP 201"))
    errors = validate_qa_output(out, ["AC-3", "AC-6"], ["AC-3", "AC-6"], EVIDENCE)
    assert errors == ["give a verdict for every api and logic criterion; missing: AC-6"]


def test_qa_row_fails_on_any_required_non_pass_or_explicit_fail() -> None:
    def report(*verdicts):
        return QAReport(cycle=1, results=list(verdicts), evidence=EVIDENCE)
    ok = QAVerdict(id="AC-3", verdict="pass", evidence=["E2"], expected="201", observed="HTTP 201")
    ui_untested = QAVerdict(id="AC-11", verdict="not_testable", expected="responsive", reason="no browser")
    assert qa_row(report(ok, ui_untested), ["AC-3"]).passed
    bad = QAVerdict(id="AC-6", verdict="fail", evidence=["E3"], expected="400 for blank", observed="HTTP 400")
    row = qa_row(report(ok, bad), ["AC-3", "AC-6"])
    assert not row.passed and (row.passing, row.total) == (1, 2)
    assert row.output_tail.startswith("AC-6 FAIL: expected 400 for blank; observed HTTP 400")
    assert "E3: POST /api/tasks raw { -> HTTP 400" in row.output_tail
    assert not qa_row(QAReport(cycle=1, status="invalid", note="max steps"), ["AC-3"]).passed


# --- gate decisions ------------------------------------------------------------------


def _gate(*rows: tuple[str, bool], qa=()) -> FinalGateResult:
    return FinalGateResult(passed=all(p for _, p in rows), qa=list(qa),
                           checks=[GateCheck(name=n, passed=p) for n, p in rows])


def test_advisory_rows_are_reported_but_do_not_decide() -> None:
    result = with_advisory(_gate(("tests", True), ("hidden_tests", False)), ["hidden_tests"])
    assert result.passed and result.advisory == ["hidden_tests"]
    with_qa = add_row(result, GateCheck(name="qa", passed=False, output_tail="AC-6 FAIL"), [])
    assert not with_qa.passed and "AC-6 FAIL" in with_qa.feedback_for_builder


def _decide(statuses, gate) -> str:
    now = datetime.now(timezone.utc)
    state = RunState(run_id="20261211-231715-build-a-loca-493e", team="t", started_at=now, updated_at=now,
                     tasks=[TaskState(id=f"T{i}", title="t", status=s) for i, s in enumerate(statuses, 1)])
    calls: list[str] = []
    fake = SimpleNamespace(state=state, _finish_partial=lambda r, reason: calls.append(reason))
    try:
        Orchestrator._partial_or_fail(fake, gate, "why")  # type: ignore[arg-type]
    except RunFailed:
        return "failed"
    return "partial" if calls else "?"


def test_partial_needs_a_qa_pass_when_qa_fails() -> None:
    good = QAVerdict(id="AC-3", verdict="pass", evidence=["E2"], expected="201", observed="HTTP 201")
    bad = QAVerdict(id="AC-6", verdict="fail", evidence=["E3"], expected="400", observed="HTTP 201")
    assert _decide(["merged"], _gate(("tests", True), ("qa", False), qa=[good, bad])) == "partial"
    assert _decide(["merged"], _gate(("tests", True), ("qa", False), qa=[bad])) == "failed"
    assert _decide(["merged"], _gate(("tests", False), ("qa", False), qa=[good, bad])) == "failed"
    advisory = with_advisory(_gate(("tests", True), ("hidden_tests", False), ("qa", False), qa=[good, bad]),
                             ["hidden_tests"])
    assert _decide(["merged"], advisory) == "partial"  # a red advisory row never needs its own pass


# --- end to end (FakeLLM, real git, gates and a real function call) -----------------


def test_qa_alone_judges_the_run_when_hidden_tests_are_off(tmp_path: Path) -> None:
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_qa", extra={"qa": {"enabled": True, "hidden_tests": "off"}})
    assert outcome == "done"
    report = QAReport.model_validate_json((store.run_dir / "qa" / "qa-1.json").read_text())
    assert [(r.id, r.verdict) for r in report.results] == [("AC-1", "pass")]
    assert report.evidence[0].output == "returned 2 (int)"  # recorded by code from the real call
    final = FinalGateResult.model_validate_json(store.final_gate_json(1).read_text())
    assert [(c.name, c.passed) for c in final.checks if c.name in ("qa", "hidden_tests")] == [("qa", True)]
    summary = store.summary_md.read_text()
    assert "## QA verification (black-box, pass 1)" in summary and "✅ AC-1 pass" in summary
    assert "no up-front hidden tests" in store.decisions_md.read_text()
    assert not store.transcript("tester", "tester", 1).exists()


def test_wrong_advisory_hidden_test_no_longer_fails_a_correct_run(tmp_path: Path) -> None:
    """The e2e_disputed Tester writes subtract(4, 4) == 8; with QA on and hidden tests
    advisory, the correct code is judged by QA and the run is done (no Fixer cycle)."""
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_qa_advisory", extra={"qa": {"enabled": True}})
    assert outcome == "done"
    final = FinalGateResult.model_validate_json(store.final_gate_json(1).read_text())
    rows = {c.name: c.passed for c in final.checks}
    assert rows["hidden_tests"] is False and rows["qa"] is True
    assert final.passed and final.advisory == ["hidden_tests"]
    assert store.load_state().final_gate_cycles == 0
    assert not store.final_gate_json(2).exists()
    assert json.loads((store.run_dir / "qa" / "qa-1.json").read_text())["status"] == "done"


def test_yaml_bare_off_means_hidden_tests_off() -> None:
    """``hidden_tests: off`` in YAML 1.1 loads as False; it must mean "off", not a config error."""
    import yaml

    from factory.config import QAConfig

    assert QAConfig.model_validate(yaml.safe_load("hidden_tests: off")).hidden_tests == "off"
    with pytest.raises(ValueError):
        QAConfig.model_validate({"hidden_tests": True})


def test_a_denied_file_read_points_the_qa_agent_at_its_real_tools(tmp_path: Path) -> None:
    """Live run 20261212-002814: QA called read_file five times, was denied each time and
    the job ended before testing anything (§23.33)."""
    from factory.engines.base import AgentJob
    from factory.llm.client import ToolCall
    from factory.tools.context import ToolContext
    from factory.tools.registry import Registry, tools_for_role

    job = AgentJob(role="qa", run_id="r", task_id=None, model="m", system_prompt="s", user_prompt="u",
                   workdir=tmp_path, write_base=None, tools=tools_for_role("qa"), max_steps=5,
                   output_model=QAOutput, output_path=None)
    out = Registry().execute(ToolCall("c", "read_file", '{"path": "app.py"}'), ToolContext(job=job, env={}))
    assert out.denied and "never read code" in out.content and "start_app" in out.content
