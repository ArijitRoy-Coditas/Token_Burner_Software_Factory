import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from factory import runstore
from factory.models import RunState
from factory.runstore import RunStore, atomic_write_json, atomic_write_text, make_run_id

NOW = datetime(2026, 12, 12, 14, 30, 5)


def test_run_id_format() -> None:
    run_id = make_run_id("Pricing page for plans!", NOW)
    prefix, _, hex_part = run_id.rpartition("-")
    assert prefix == "20261212-143005-pricing-page"
    assert len(hex_part) == 4 and int(hex_part, 16) >= 0
    assert runstore.is_valid_run_id(run_id)


@pytest.mark.parametrize(
    ("title", "slug"),
    [("Pricing", "pricing"), ("  ##Fix: login -- bug  ", "fix-login-bu"), ("日本語", "run"), ("a-b-c-d-e-f-g-h", "a-b-c-d-e-f")],
)
def test_slug(title: str, slug: str) -> None:
    assert runstore.slugify(title) == slug
    assert runstore.is_valid_run_id(make_run_id(title, NOW))


def test_run_ids_unique_within_one_second(tmp_path: Path) -> None:
    ids = {RunStore.create(tmp_path, "pricing", NOW).run_id for _ in range(50)}
    assert len(ids) == 50
    assert all(i.startswith("20261212-143005-pricing-") for i in ids)


def test_create_retries_on_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    values = iter([b"\xa3\xf9", b"\xa3\xf9", b"\x00\x01"])
    monkeypatch.setattr(runstore.os, "urandom", lambda n: next(values))
    first = RunStore.create(tmp_path, "pricing", NOW)
    second = RunStore.create(tmp_path, "pricing", NOW)
    assert first.run_id == "20261212-143005-pricing-a3f9"
    assert second.run_id == "20261212-143005-pricing-0001"


def test_layout(tmp_path: Path) -> None:
    store = RunStore.create(tmp_path, "pricing", NOW)
    run = tmp_path / "runs" / store.run_id
    ws = tmp_path / "workspace" / store.run_id
    assert store.run_dir == run and run.is_dir() and ws.is_dir()
    assert (run / "hidden_tests" / "files").is_dir()
    assert store.repo_dir == ws / "repo"
    assert store.tester_worktree == ws / "wt" / "_tester"
    assert store.task_worktree("T2") == ws / "wt" / "T2"
    assert store.gate_worktree == ws / "gate" and store.red_worktree == ws / "red"
    assert store.state_json == run / "state.json"
    assert store.manifest_json == run / "hidden_tests" / "manifest.json"
    assert store.builder_report_json("T1", 2) == run / "tasks" / "T1" / "run-2" / "builder_report.json"
    assert store.task_gate_json("T1", 2) == run / "tasks" / "T1" / "run-2" / "gate.json"
    assert store.review_json("T1", 1) == run / "tasks" / "T1" / "review-1.json"
    assert store.final_gate_json(1) == run / "final_gate-1.json"
    assert store.transcript("builder", "T1", 3) == run / "transcripts" / "builder-T1-3.jsonl"


@pytest.mark.parametrize("bad", ["../x", "a/b", "..", ""])
def test_path_parts_cannot_escape(tmp_path: Path, bad: str) -> None:
    store = RunStore.create(tmp_path, "pricing", NOW)
    with pytest.raises(ValueError):
        store.task_dir(bad)


@pytest.mark.parametrize("bad", ["../../etc", "20261212-143005-x", "x"])
def test_open_rejects_bad_run_ids(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        RunStore.open(tmp_path, bad)


def test_open_existing_and_missing(tmp_path: Path) -> None:
    store = RunStore.create(tmp_path, "pricing", NOW)
    assert RunStore.open(tmp_path, store.run_id) == store
    with pytest.raises(FileNotFoundError):
        RunStore.open(tmp_path, "20261212-143005-pricing-ffff")


def test_atomic_write_creates_and_replaces(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "state.json"
    atomic_write_text(path, "one")
    atomic_write_text(path, "two")
    assert path.read_text() == "two"
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_atomic_write_failure_keeps_old_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    atomic_write_text(path, "old")

    def crash(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(runstore.os, "replace", crash)
    with pytest.raises(OSError):
        atomic_write_text(path, "new")
    assert path.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_atomic_write_fsyncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = os.fsync
    monkeypatch.setattr(runstore.os, "fsync", lambda fd: (calls.append(fd), real(fd)))
    atomic_write_json(tmp_path / "x.json", {"a": 1})
    assert calls
    assert json.loads((tmp_path / "x.json").read_text()) == {"a": 1}


def test_state_save_and_load(tmp_path: Path) -> None:
    store = RunStore.create(tmp_path, "pricing", NOW)
    started = datetime(2026, 1, 1, 9, 0, 0, tzinfo=timezone.utc)
    state = RunState(run_id=store.run_id, team="agent-grid", started_at=started, updated_at=started)
    saved = store.save_state(state)
    assert saved.updated_at > started
    assert json.loads(store.state_json.read_text())["tokens"] == {"in": 0, "out": 0}
    assert store.load_state() == saved


def test_read_model_or_none(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    assert runstore.read_model_or_none(path, RunState) is None
    path.write_text("{not json")
    assert runstore.read_model_or_none(path, RunState) is None
