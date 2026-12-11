"""The only module that reads secret values from the environment (SPEC §10.3)
or from the secrets file (``~/.config/factory/secrets.env``, §15 Models).

- ``get(name)``: the value. Only ``llm/client.py``, ``vcs/github.py`` and
  ``engines/opencode.py`` may call it.
- ``is_set(name)``: a bool. Used by ``config.py``; never exposes the value.
- ``redaction_values()`` / ``redact()``: used by the event and transcript writers.
- ``load_file`` / ``save_key`` / ``remove_key`` / ``key_hint`` / ``child_env``: the dashboard's
  secrets file. Loaded values live in this module only (``os.environ`` is not
  changed); they win over the environment for the names the file defines. A key
  is only ever shown as its last 4 characters.
"""

import os
import re
import threading
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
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
_file_values: dict[str, str] = {}  # loaded from the secrets file (load_file)

DEFAULT_SECRETS_FILE = Path("~/.config/factory/secrets.env")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
# What save_key accepts: a value that ``source`` reads back unchanged without quotes.
_KEY_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=:@-]{8,512}$")
_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
KEY_SHAPE_MESSAGE = "the key must be 8-512 characters of letters, digits and ._~+/=:@- (no spaces or quotes)"
HINT_MIN_LENGTH = 12  # shorter keys show only "set": the last 4 would be too much of them


class SecretNotSet(KeyError):
    """A required secret environment variable is missing or empty."""


def _value(name: str) -> str | None:
    with _lock:
        loaded = _file_values.get(name)
    return loaded or os.environ.get(name) or None


def get(name: str) -> str:
    """Return the value of secret ``name`` (secrets file, else env). Raises SecretNotSet."""
    value = _value(name)
    if not value:
        raise SecretNotSet(f"environment variable {name} is not set")
    return value


def is_set(name: str) -> bool:
    """True if ``name`` is set and non-empty (secrets file or env). Never returns the value."""
    return bool(_value(name))


# --- secrets file -----------------------------------------------------------


class SecretsFileError(ValueError):
    """A key or name that cannot be stored safely in the secrets file."""


def secrets_file_path(path: Path | None = None) -> Path:
    return Path(path or DEFAULT_SECRETS_FILE).expanduser()


def _unquote(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return raw


def read_file(path: Path) -> dict[str, str]:
    """``NAME=value`` lines (``export`` and matching quotes allowed; ``#`` comments skipped)."""
    path = Path(path)
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if match:
            values[match.group(1)] = _unquote(match.group(2))
    return values


def load_file(path: Path | None = None) -> list[str]:
    """(Re)load the secrets file into this module. Returns the names it defines
    (and registers them for redaction). A missing file loads nothing."""
    values = read_file(secrets_file_path(path))
    with _lock:
        _file_values.clear()
        _file_values.update({k: v for k, v in values.items() if v})
        _registered.update(values)
    return sorted(values)


def valid_key_value(value: str) -> bool:
    """True if ``value`` can be written as ``NAME=value`` and read back by ``source`` unchanged."""
    return bool(_KEY_VALUE_RE.match(value.strip()))


def clear_file_values() -> None:
    """Forget everything ``load_file`` loaded (tests)."""
    with _lock:
        _file_values.clear()


def save_key(name: str, value: str, path: Path | None = None) -> None:
    """Set ``name=value`` in the secrets file: atomic write, mode 600, every other
    line kept as it is, the directory created with mode 700. Then reload it."""
    if not ENV_NAME_RE.match(name):
        raise SecretsFileError(f"invalid env var name {name!r}")
    value = value.strip()
    if not valid_key_value(value):
        raise SecretsFileError(KEY_SHAPE_MESSAGE)
    target = secrets_file_path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = target.read_text(encoding="utf-8").splitlines() if target.is_file() else []
    new_line, replaced, out = f"{name}={value}", False, []
    for line in lines:
        match = _LINE_RE.match(line)
        if match and match.group(1) == name and not line.lstrip().startswith("#"):
            if not replaced:
                out.append(new_line)
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(new_line)
    _write_private(target, "\n".join(out) + "\n")
    register_names([name])
    load_file(target)


def remove_key(name: str, path: Path | None = None) -> bool:
    """Remove every ``name=…`` line from the secrets file (atomic, mode 600, other
    lines kept), then reload it. True if a line was removed. The name stays
    registered for redaction."""
    if not ENV_NAME_RE.match(name):
        raise SecretsFileError(f"invalid env var name {name!r}")
    target = secrets_file_path(path)
    if not target.is_file():
        return False
    lines = target.read_text(encoding="utf-8").splitlines()
    out = [line for line in lines
           if line.lstrip().startswith("#") or not ((m := _LINE_RE.match(line)) and m.group(1) == name)]
    if len(out) == len(lines):
        return False
    _write_private(target, "\n".join(out) + "\n" if out else "")
    load_file(target)
    return True


def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)


def key_hint(name: str) -> dict[str, Any]:
    """``{"set": bool, "hint": "…abcd" | ""}``: never more than the last 4 characters."""
    value = _value(name)
    if not value:
        return {"set": False, "hint": ""}
    return {"set": True, "hint": "…" + value[-4:] if len(value) >= HINT_MIN_LENGTH else ""}


def child_env(names: Iterable[str], source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for a ``factory run`` the dashboard starts: this process's env
    plus the secrets-file values of ``names``. The factory itself, not an agent:
    agent subprocesses still get the scrubbed env (§10.3)."""
    env = dict(os.environ if source is None else source)
    with _lock:
        for name in names:
            if _file_values.get(name):
                env[name] = _file_values[name]
    return env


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
    with _lock:
        values.update(_file_values.values())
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
