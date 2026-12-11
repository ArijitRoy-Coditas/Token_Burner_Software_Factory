from pathlib import Path

import pytest

from factory import secrets


@pytest.fixture(autouse=True)
def _clean_secret_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Each test starts with no registered secret names and no secrets-file values,
    and can never read the real ~/.config/factory/secrets.env."""
    monkeypatch.setattr(secrets, "_registered", set())
    monkeypatch.setattr(secrets, "_file_values", {})
    monkeypatch.setattr(secrets, "DEFAULT_SECRETS_FILE", tmp_path / "default-secrets.env")
