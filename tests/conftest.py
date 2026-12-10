import pytest

from factory import secrets


@pytest.fixture(autouse=True)
def _clean_secret_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no registered secret names."""
    monkeypatch.setattr(secrets, "_registered", set())
