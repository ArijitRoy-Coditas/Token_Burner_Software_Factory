import json
import threading
from pathlib import Path

import pytest

from factory import secrets
from factory.events import EventWriter, read_events

KEY = "sk-live-abcdefghijklmnopqrstuvwxyz0123"
RUN_ID = "20261212-143005-pricing-a3f9"


def test_get_and_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_TEST_KEY", "value-123456")
    monkeypatch.setenv("FACTORY_EMPTY", "")
    assert secrets.get("FACTORY_TEST_KEY") == "value-123456"
    assert secrets.is_set("FACTORY_TEST_KEY") is True
    assert secrets.is_set("FACTORY_EMPTY") is False
    with pytest.raises(secrets.SecretNotSet) as exc:
        secrets.get("FACTORY_EMPTY")
    assert "FACTORY_EMPTY" in str(exc.value)


def test_redaction_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_PROVIDER_CRED", "configured-value-1")
    monkeypatch.setenv("SOME_API_TOKEN", "token-looking-value")
    monkeypatch.setenv("SHORT_KEY", "abc")
    assert "configured-value-1" not in secrets.redaction_values()
    secrets.register_names(["MY_PROVIDER_CRED"])
    values = secrets.redaction_values()
    assert "configured-value-1" in values
    assert "token-looking-value" in values  # name ends with _TOKEN
    assert "abc" not in values  # too short to redact by value
    assert values == sorted(values, key=len, reverse=True)


@pytest.mark.parametrize(
    "leak",
    [
        "AKIAABCDEFGHIJKLMNOP",
        "ghp_" + "a" * 36,
        "-----BEGIN RSA PRIVATE KEY-----",
        'password = "hunter2hunter2"',
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ],
)
def test_redact_patterns(leak: str) -> None:
    redacted = secrets.redact(f"before {leak} after")
    assert leak not in redacted and secrets.REDACTED in redacted


@pytest.mark.parametrize(
    "key",
    ["api_key", "API_KEY", "x-api-key", "apiKey", "token", "access_token", "GITHUB_TOKEN", "secret",
     "client_secret", "password", "Password", "authorization", "Authorization", "proxy-authorization",
     "secret_key", "private_key"],
)
def test_redact_obj_redacts_values_under_secret_keys(key: str) -> None:
    data = {"outer": {key: "short1", "nested": [{key: {"deep": "x"}}]}, key: 12345}
    redacted = secrets.redact_obj(data, [])
    assert redacted == {
        "outer": {key: secrets.REDACTED, "nested": [{key: secrets.REDACTED}]},
        key: secrets.REDACTED,
    }


@pytest.mark.parametrize("key", ["tokens_in", "tokens_out", "max_tokens", "keyboard", "author", "monkey", "secretary"])
def test_redact_obj_keeps_ordinary_keys(key: str) -> None:
    assert secrets.redact_obj({key: "visible-value"}, []) == {key: "visible-value"}


def test_redact_obj_keeps_null_and_bool_under_secret_keys() -> None:
    assert secrets.redact_obj({"token": None, "password": False}, []) == {"token": None, "password": False}


def test_event_writer_redacts_secret_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_MAIN_KEY", KEY)
    secrets.register_names(["FACTORY_MAIN_KEY"])
    writer = EventWriter(tmp_path / "events.jsonl", RUN_ID)
    writer.emit(
        "tool_call", station="build", task="T1", role="builder",
        detail={"args": {"cmd": f"curl -H 'Authorization: {KEY}'"}, "list": [KEY], KEY: "as key"},
    )
    text = (tmp_path / "events.jsonl").read_text()
    assert KEY not in text
    assert secrets.REDACTED in text
    event = json.loads(text)
    assert event["type"] == "tool_call" and event["task"] == "T1"
    assert "model" not in event  # None fields are left out


def test_event_writer_redacts_secret_keys_in_detail(tmp_path: Path) -> None:
    writer = EventWriter(tmp_path / "events.jsonl", RUN_ID)
    writer.emit("model_call", tokens_in=10, tokens_out=2, detail={"headers": {"Authorization": "Bearer abc"}})
    event = json.loads((tmp_path / "events.jsonl").read_text())
    assert event["detail"]["headers"]["Authorization"] == secrets.REDACTED
    assert (event["tokens_in"], event["tokens_out"]) == (10, 2)


def test_event_writer_lines_parse_back(tmp_path: Path) -> None:
    writer = EventWriter(tmp_path / "events.jsonl", RUN_ID)
    writer.emit("phase_change", detail={"to": "mapping", "note": "line\nbreak"})
    writer.emit("model_call", role="mapper", model="main/m", tokens_in=10, tokens_out=2, cost_usd=0.0, duration_ms=5)
    events = read_events(tmp_path / "events.jsonl")
    assert [e.type for e in events] == ["phase_change", "model_call"]
    assert events[0].detail["note"] == "line\nbreak"


def test_event_writer_is_thread_safe(tmp_path: Path) -> None:
    writer = EventWriter(tmp_path / "events.jsonl", RUN_ID)

    def burst() -> None:
        for i in range(50):
            writer.emit("tool_call", detail={"i": i, "pad": "x" * 2000})

    threads = [threading.Thread(target=burst) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(read_events(tmp_path / "events.jsonl")) == 200


def test_unknown_event_type_is_rejected(tmp_path: Path) -> None:
    writer = EventWriter(tmp_path / "events.jsonl", RUN_ID)
    with pytest.raises(ValueError):
        writer.emit("chat")  # type: ignore[arg-type]
    assert read_events(tmp_path / "events.jsonl") == []
