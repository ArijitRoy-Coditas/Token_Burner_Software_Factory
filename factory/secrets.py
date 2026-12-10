"""The only module that reads secret values from the environment (SPEC §10.3).

- ``get(name)``: the value. Only ``llm/client.py``, ``vcs/github.py`` and
  ``engines/opencode.py`` may call it.
- ``is_set(name)``: a bool. Used by ``config.py``; never exposes the value.
- ``redaction_values()`` / ``redact()``: used by the event and transcript writers.
"""

import os
import re
import threading
from collections.abc import Iterable
from typing import Any

REDACTED = "[REDACTED]"

# Values shorter than this are not redacted by value: replacing every "1" or
# "true" in a log would make it unreadable. Real keys are far longer.
MIN_REDACT_LENGTH = 6

# Dict keys whose values are always redacted (after snake_casing the key):
# api_key, x-api-key, apiKey, access_token, client_secret, password, Authorization...
# Anchored at the end so counters like tokens_in or max_tokens stay readable.
_SECRET_DICT_KEY_RE = re.compile(
    r"(?:^|_)(?:api_?key|token|secret|password|passwd|authorization|(?:secret|private|access)_key)$"
)

# Env var names whose values are always treated as secret, configured or not.
_SECRET_NAME_RE = re.compile(r"(?:_KEY|_TOKEN|_SECRET|_PASSWORD)$", re.IGNORECASE)

# Secrets patterns (SPEC §11.4). Shared with the secrets gate.
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),  # GitHub fine-grained token
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),  # private key header
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password)\s*[:=]\s*['\"][^'\"]{8,}['\"]?"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # JWT
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),  # OpenAI-style API key
)

_registered: set[str] = set()
_lock = threading.Lock()


class SecretNotSet(KeyError):
    """A required secret environment variable is missing or empty."""


def get(name: str) -> str:
    """Return the value of secret env var ``name``. Raises SecretNotSet."""
    value = os.environ.get(name)
    if not value:
        raise SecretNotSet(f"environment variable {name} is not set")
    return value


def is_set(name: str) -> bool:
    """True if env var ``name`` is set and non-empty. Never returns the value."""
    return bool(os.environ.get(name))


def register_names(names: Iterable[str]) -> None:
    """Record configured ``*_env`` names so their values get redacted."""
    with _lock:
        _registered.update(n for n in names if n)


def redaction_values() -> list[str]:
    """Values to redact: configured ``*_env`` variables plus any env var whose
    name looks secret. Longest first, so overlapping values redact fully."""
    with _lock:
        names = set(_registered)
    names.update(n for n in os.environ if _SECRET_NAME_RE.search(n))
    values = {os.environ.get(n, "") for n in names}
    return sorted((v for v in values if len(v) >= MIN_REDACT_LENGTH), key=len, reverse=True)


def redact(text: str, values: list[str] | None = None) -> str:
    """Replace every secret value and secrets-pattern match with [REDACTED]."""
    for value in redaction_values() if values is None else values:
        text = text.replace(value, REDACTED)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def is_secret_key(key: str) -> bool:
    """True if a dict key names a secret (api_key, token, password, Authorization...)."""
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return bool(_SECRET_DICT_KEY_RE.search(re.sub(r"[-. ]", "_", snake).lower()))


def _redact_item(key: Any, value: Any, values: list[str]) -> Any:
    if isinstance(key, str) and is_secret_key(key) and value is not None and not isinstance(value, bool):
        return REDACTED
    return redact_obj(value, values)


def redact_obj(obj: Any, values: list[str] | None = None) -> Any:
    """Recursively redact strings inside dicts, lists and tuples. Values under a
    secret-looking key (``is_secret_key``) are replaced whole."""
    if values is None:
        values = redaction_values()
    if isinstance(obj, str):
        return redact(obj, values)
    if isinstance(obj, dict):
        return {redact_obj(k, values): _redact_item(k, v, values) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, values) for v in obj]
    return obj
