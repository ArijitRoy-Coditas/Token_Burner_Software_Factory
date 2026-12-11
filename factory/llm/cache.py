"""Prompt -> response cache (SPEC §9.3). Off by default; for prompt development only.

Key = sha256(model id + messages + tools). One JSON file per key under
``<factory_home>/cache/``. ``factory eval`` forces the cache off.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

from factory.runstore import atomic_write_text


def cache_key(model_id: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None,
              extra_body: dict[str, Any] | None = None) -> str:
    """``extra_body`` (request options beyond model/messages/tools, e.g. NVIDIA
    ``chat_template_kwargs``) is part of the key only when set, so keys for
    plain requests are unchanged."""
    keyed: dict[str, Any] = {"model": model_id, "messages": messages, "tools": tools}
    if extra_body:
        keyed["extra_body"] = extra_body
    payload = json.dumps(
        keyed,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ResponseCache:
    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        """The stored assistant message, or None on a miss or unreadable entry."""
        try:
            data = json.loads(self._path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def put(self, key: str, message: dict[str, Any]) -> None:
        atomic_write_text(self._path(key), json.dumps(message, ensure_ascii=False))
