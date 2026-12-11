"""The dashboard's Result page (SPEC §23.34), on a real finished FakeLLM run: where the
code is, what changed, a file viewer limited to changed files, a zip download, and
running the delivered app from a fresh checkout under the QA start rules."""

import io
import subprocess
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from factory.dashboard.app import DashboardContext, create_app
from factory.models import QAEvidence, QAReport
from factory.runstore import atomic_write_json

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture
def finished(tmp_path: Path):
    """A done run (subtract added, QA on) and a dashboard client on its factory home."""
    from tests.e2e_helpers import run_scenario

    outcome, store, _ = run_scenario(tmp_path, "e2e_qa", extra={"qa": {"enabled": True, "hidden_tests": "off"}})
    assert outcome == "done"
    cfg = tmp_path / "factory.yaml"
    cfg.write_text("team: t\n", encoding="utf-8")
    ctx = DashboardContext(home=store.home, config_path=cfg, cwd=tmp_path, port=PORT,
                           secrets_path=tmp_path / "secrets.env")
    client = TestClient(create_app(ctx), base_url=BASE, client=("127.0.0.1", 50000))
    yield ctx, client, store
    from factory.dashboard import result_api

    result_api.stop_all(ctx.previews)


def test_result_says_where_the_code_is_and_what_changed(finished) -> None:
    _, client, store = finished
    body = client.get("/api/result").json()
    assert body["phase"] == "done" and body["branch"] == f"factory/{store.run_id}"
    assert body["in_source_repo"] is True and body["pr_url"].startswith("local://")
    assert body["commands"]["checkout"].endswith(f"checkout factory/{store.run_id}")
    assert body["files"] == [{"path": "calc.py", "status": "modified", "added": 4, "removed": 0}]
    assert body["qa"] == {"status": "done", "passed": 1, "total": 1}
    assert body["start_command"] is None  # a library: QA only called a function
    assert store.load_state().pr_url == body["pr_url"]


def test_file_view_shows_code_and_diff_of_changed_files_only(finished) -> None:
    _, client, _ = finished
    view = client.get("/api/result/file", params={"path": "calc.py"}).json()
    assert "def subtract(a, b):\n    return a - b" in view["content"]
    assert "+def subtract(a, b):" in view["diff"] and not view["deleted"]
    for path in ("test_calc.py", "../../etc/passwd", ".git/config"):
        assert client.get("/api/result/file", params={"path": path}).status_code == 404


def test_download_is_a_zip_of_the_delivered_tree(finished) -> None:
    _, client, store = finished
    resp = client.get("/api/result/download")
    assert resp.status_code == 200 and resp.headers["content-type"] == "application/zip"
    assert f'filename="{store.run_id}.zip"' in resp.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    assert f"{store.run_id}/calc.py" in names and f"{store.run_id}/test_calc.py" in names


def test_a_library_result_has_no_app_to_run(finished) -> None:
    _, client, _ = finished
    resp = client.post("/api/result/run", json={}, headers={"Origin": BASE})
    assert resp.status_code == 400 and "no start command" in resp.json()["detail"]


APP = '''import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer

p = argparse.ArgumentParser()
p.add_argument("--port", type=int)
a = p.parse_args()


class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"delivered app")


HTTPServer(("127.0.0.1", a.port), H).serve_forever()
'''


def _deliver_app(store, command: str) -> None:
    """Add an app to the run branch and a QA pass that started it with ``command``."""
    repo = store.repo_dir
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "checkout", "-q", f"factory/{store.run_id}"], check=True)
    (repo / "app.py").write_text(APP)
    subprocess.run([*git, "add", "app.py"], check=True)
    subprocess.run([*git, "commit", "-qm", "app"], check=True)
    ev = QAEvidence(id="E1", action="start_app", request=command, output="app started: ...")
    atomic_write_json(Path(store.run_dir) / "qa" / "qa-2.json", QAReport(cycle=2, evidence=[ev]))


def test_run_app_starts_the_delivered_app_and_stop_ends_it(finished) -> None:
    ctx, client, store = finished
    _deliver_app(store, "python app.py --port {port}")
    assert client.get("/api/result").json()["start_command"] == "python app.py --port {port}"
    started = client.post("/api/result/run", json={}, headers={"Origin": BASE})
    assert started.status_code == 200, started.text
    url = started.json()["url"]
    assert url.startswith("http://127.0.0.1:")
    assert httpx.get(url, trust_env=False, timeout=5).text == "delivered app"
    assert client.get("/api/result").json()["preview"]["running"] is True
    session = ctx.previews[store.run_id].session
    assert client.post("/api/result/stop", json={}, headers={"Origin": BASE}).json() == {"stopped": True}
    time.sleep(0.2)
    assert not session.running and client.get("/api/result").json()["preview"]["running"] is False


def test_a_recorded_start_command_still_obeys_the_qa_rules(finished) -> None:
    _, client, store = finished
    _deliver_app(store, "bash -c 'python app.py'")
    resp = client.post("/api/result/run", json={}, headers={"Origin": BASE})
    assert resp.status_code == 400 and "must begin with one of" in resp.json()["detail"]


def test_run_app_needs_a_same_origin_post(finished) -> None:
    _, client, _ = finished
    assert client.post("/api/result/run", json={}, headers={"Origin": "http://evil.example"}).status_code == 403
