"""One process per run (SPEC §23.14): the run lock, resume refused while a run is
live, `factory run` reading the secrets file, and the dashboard Resume button."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import typer

from factory import cli, secrets
from factory.llm.client import LLMClient
from factory.orchestrator import Orchestrator
from factory.runstore import RunBusy, RunStore, lock_run, run_is_live

from tests.e2e_helpers import make_config, make_repo, make_ticket
from tests.test_dashboard import setup, ui_source  # noqa: F401 - pytest fixture

RUN = "20261211-140908-build-a-smal-8d8d"


def _store(tmp_path: Path) -> RunStore:
    store = RunStore(tmp_path / "home", RUN)
    store.ensure_layout()
    return store


# --- the lock -------------------------------------------------------------------------


def test_second_lock_is_refused_until_the_first_is_released(tmp_path: Path) -> None:
    store = _store(tmp_path)
    held = lock_run(store)
    with pytest.raises(RunBusy, match="already running"):
        lock_run(store, wait=0.1)
    held.close()
    lock_run(store, wait=0).close()


def test_liveness_probe_never_creates_the_lock_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert run_is_live(store) is False and not store.lock_file.exists()
    held = lock_run(store)
    assert run_is_live(store) is True
    held.close()
    assert run_is_live(store) is False


def test_a_killed_process_leaves_the_run_unlocked(tmp_path: Path) -> None:
    store = _store(tmp_path)
    code = ("import sys, time; from pathlib import Path; from factory.runstore import RunStore, lock_run; "
            f"h = lock_run(RunStore(Path({str(store.home)!r}), {RUN!r})); print('locked', flush=True); time.sleep(60)")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "locked"
        assert run_is_live(store) is True
    finally:
        if sys.platform == "win32":  # a venv python.exe is a launcher: kill its interpreter child too
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        proc.kill()
        proc.wait()
    assert run_is_live(store) is False


def test_resume_of_a_live_run_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    source = tmp_path / "source"
    make_repo(source)
    config = make_config(tmp_path)
    with LLMClient(config) as client:
        orch = Orchestrator.start(config, client, ticket_path=make_ticket(tmp_path / "t.md"),
                                  repo_source=source, skip_doctor=True)
        store = orch.store
        Path(store.stop_file).write_text("stop\n", encoding="utf-8")
        held = lock_run(store)  # another process is working on it
        with pytest.raises(RunBusy):
            Orchestrator.resume(config, client, store.run_id, skip_doctor=True)
        assert Path(store.stop_file).exists()  # resume touched nothing
        held.close()
        resumed = Orchestrator.resume(config, client, store.run_id, skip_doctor=True)
        assert run_is_live(store) is True  # held from resume() through run()
        resumed._lock.close()  # type: ignore[union-attr]


# --- `factory run` reads the secrets file ------------------------------------------------


def test_cli_config_uses_keys_from_the_secrets_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTORY_TEST_DASH_KEY", raising=False)
    cfg = tmp_path / "factory.yaml"
    cfg.write_text(f"""team: t
home: {tmp_path / 'home'}
providers:
  groq: {{type: openai, base_url: "http://x", api_key_env: FACTORY_TEST_DASH_KEY}}
models:
  m: {{provider: groq, id: x, context: 1000}}
default: {{model: m}}
""", encoding="utf-8")
    with pytest.raises(typer.Exit):
        cli._load(cfg)
    secrets.DEFAULT_SECRETS_FILE.write_text("FACTORY_TEST_DASH_KEY=from-file\n", encoding="utf-8")
    assert cli._load(cfg).team == "t"


# --- dashboard Resume -----------------------------------------------------------------------


def _set_phase(store: RunStore, phase: str) -> None:
    store.save_state(store.load_state().model_copy(update={"phase": phase}))


def test_state_says_whether_the_run_is_live(setup) -> None:  # noqa: F811
    _, client, store, _ = setup
    assert client.get("/api/state").json()["live"] is False
    held = lock_run(store)
    assert client.get("/api/state").json()["live"] is True
    held.close()


def test_resume_button_starts_factory_run_resume(setup, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ctx, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    _set_phase(store, "building")
    resp = client.post("/api/resume", json={"run": store.run_id})
    assert resp.status_code == 200, resp.text
    launch_id = resp.json()["launch_id"]
    argv, log, cwd = launcher.calls[0]
    run_id_file = ctx.home / "launches" / launch_id / "run_id"
    assert argv[1:] == ["-m", "factory.cli", "run", "--resume", store.run_id, "--config", str(ctx.config_path),
                        "--no-dashboard", "--run-id-file", str(run_id_file)]
    assert client.get(f"/api/launch/{launch_id}").json()["status"] == "starting"


@pytest.mark.parametrize("phase, live, message", [
    ("building", True, "already running"),
    ("done", False, "is done"),
    ("failed", False, "cannot be resumed"),
])
def test_resume_refused(setup, monkeypatch: pytest.MonkeyPatch, phase: str, live: bool,  # noqa: F811
                        message: str) -> None:
    _, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    _set_phase(store, phase)
    held = lock_run(store) if live else None
    try:
        resp = client.post("/api/resume", json={"run": store.run_id})
    finally:
        if held is not None:
            held.close()
    assert resp.status_code == 409 and message in resp.json()["detail"]
    assert launcher.calls == []


def test_resume_refuses_missing_key_and_unknown_run(setup, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _, client, store, launcher = setup
    monkeypatch.delenv("FACTORY_TEST_DASH_KEY", raising=False)
    _set_phase(store, "building")
    resp = client.post("/api/resume", json={"run": store.run_id})
    assert resp.status_code == 400 and "FACTORY_TEST_DASH_KEY" in resp.json()["detail"]
    assert client.post("/api/resume", json={"run": "20990101-000000-nope-0000"}).status_code == 404
    assert launcher.calls == []


def test_page_has_a_resume_button() -> None:
    src = ui_source("views/LiveView.tsx")
    assert '"/api/resume"' in src and ">Resume</button>" in src
    assert "!state.live && !finished" in src  # only for a run no process works on that can be resumed


# --- dashboard Run again (a failed run cannot be resumed, §23.14) ----------------------------


def _save_inputs(tmp_path: Path, store: RunStore) -> tuple[Path, Path]:
    repo = tmp_path / "source"
    make_repo(repo)
    ticket = make_ticket(tmp_path / "t.md")
    (Path(store.run_dir) / "inputs.json").write_text(
        json.dumps({"repo_source": str(repo), "ticket_path": str(ticket)}), encoding="utf-8")
    return repo, ticket


def test_run_again_starts_a_new_run_with_the_same_ticket_and_repo(setup, tmp_path: Path,  # noqa: F811
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    repo, ticket = _save_inputs(tmp_path, store)
    _set_phase(store, "failed")
    resp = client.post("/api/rerun", json={"run": store.run_id})
    assert resp.status_code == 200, resp.text
    launch_dir = ctx.home / "launches" / resp.json()["launch_id"]
    argv, _, _ = launcher.calls[0]
    assert argv[1:] == ["-m", "factory.cli", "run", "--ticket", str(launch_dir / "ticket.md"),
                        "--repo", str(repo.resolve()), "--config", str(ctx.config_path), "--no-dashboard",
                        "--run-id-file", str(launch_dir / "run_id")]
    assert (launch_dir / "ticket.md").read_text(encoding="utf-8").strip() == ticket.read_text(encoding="utf-8").strip()
    assert store.load_state().phase == "failed"  # the failed run is left as it was


@pytest.mark.parametrize("phase, live, inputs, message", [
    ("building", False, True, "only a failed run"),
    ("done", False, True, "only a failed run"),
    ("failed", True, True, "already running"),
    ("failed", False, False, "no saved ticket and repo"),
])
def test_run_again_refused(setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                           phase: str, live: bool, inputs: bool, message: str) -> None:
    _, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    if inputs:
        _save_inputs(tmp_path, store)
    _set_phase(store, phase)
    held = lock_run(store) if live else None
    try:
        resp = client.post("/api/rerun", json={"run": store.run_id})
    finally:
        if held is not None:
            held.close()
    assert resp.status_code == 409 and message in resp.json()["detail"]
    assert launcher.calls == []


def test_page_has_a_run_again_button_and_no_resume_command_for_finished_runs() -> None:
    src = ui_source("views/LiveView.tsx")
    assert '"/api/rerun"' in src and ">Run again</button>" in src
    assert '!state.live && state.phase === "failed"' in src
    assert '{!finished && <div className="cmd-line"><span className="muted">Resume</span>' in src


# --- dashboard Re-check (§23.38) ------------------------------------------------------------


def _finish_tasks(store: RunStore, phase: str, statuses: tuple[str, ...] = ("merged",)) -> None:
    state = store.load_state()
    tasks = [state.tasks[i % len(state.tasks)].model_copy(update={"id": f"T{i + 1}", "status": s})
             for i, s in enumerate(statuses)]
    store.save_state(state.model_copy(update={"phase": phase, "tasks": tasks}))


def test_recheck_button_starts_factory_recheck(setup, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ctx, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    _finish_tasks(store, "partial", ("merged", "failed"))
    resp = client.post("/api/recheck", json={"run": store.run_id})
    assert resp.status_code == 200, resp.text
    argv, _, _ = launcher.calls[0]
    run_id_file = ctx.home / "launches" / resp.json()["launch_id"] / "run_id"
    assert argv[1:] == ["-m", "factory.cli", "recheck", store.run_id, "--config", str(ctx.config_path),
                        "--run-id-file", str(run_id_file)]


@pytest.mark.parametrize("phase, statuses, message", [
    ("done", ("merged",), "only a failed or partial run"),
    ("building", ("merged",), "only a failed or partial run"),
    ("failed", ("merged", "pending"), "did not finish building"),
])
def test_recheck_refused(setup, monkeypatch: pytest.MonkeyPatch, phase, statuses, message) -> None:  # noqa: F811
    _, client, store, launcher = setup
    monkeypatch.setenv("FACTORY_TEST_DASH_KEY", "k")
    _finish_tasks(store, phase, statuses)
    resp = client.post("/api/recheck", json={"run": store.run_id})
    assert resp.status_code == 409 and message in resp.json()["detail"]
    assert launcher.calls == []


def test_page_has_a_recheck_button() -> None:
    src = ui_source("views/LiveView.tsx")
    assert '"/api/recheck"' in src and ">Re-check</button>" in src
