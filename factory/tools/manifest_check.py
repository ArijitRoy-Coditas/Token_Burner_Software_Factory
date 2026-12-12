"""Check a package.json's dependencies against the registry as soon as an agent writes it
(§23.49). A made-up package (live run 20261212-121321: ``@vitest/globals``) used to be
found only by the gate's install, after the Builder had finished, wasting a whole builder
run. Read-only registry lookups (``npm view``), cached per run; never fails the write."""

import json
import threading
from collections.abc import Mapping
from pathlib import Path

from factory.sandbox.commands import execute

_cache: dict[str, bool] = {}
_lock = threading.Lock()
VIEW_TIMEOUT_S = 20
MAX_LOOKUPS = 40


def _exists(spec: str, cwd: Path, env: Mapping[str, str]) -> bool | None:
    with _lock:
        if spec in _cache:
            return _cache[spec]
    result = execute(f"npm view {spec} version --json", cwd, env, VIEW_TIMEOUT_S, 20)
    if result.error or result.timed_out:
        return None  # offline or npm missing: say nothing
    text = result.output or ""
    if result.exit_code == 0:
        ok = bool(text.strip()) and text.strip() not in ("", "[]", '""')
    elif "E404" in text or "404" in text:
        ok = False
    else:
        return None
    with _lock:
        _cache[spec] = ok
    return ok


def check_package_json(path: Path, workdir: Path, env: Mapping[str, str]) -> str:
    """"" when every declared dependency exists, else a note for the agent."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"\nwarning: {path.name} is not valid JSON ({exc}); npm cannot install it."
    missing: list[str] = []
    looked = 0
    for section in ("dependencies", "devDependencies"):
        deps = data.get(section) if isinstance(data, dict) else None
        if not isinstance(deps, dict):
            continue
        for name, version in deps.items():
            if looked >= MAX_LOOKUPS or not isinstance(version, str):
                continue
            if any(version.startswith(p) for p in ("file:", "link:", "workspace:", "git", "http", "npm:")):
                continue
            if any((d / "node_modules" / name).exists() for d in (Path(path).parent, Path(workdir))):
                continue  # installed already (e.g. from a private registry): known good
            looked += 1
            spec = f"{name}@{version}" if version.strip() not in ("", "*", "latest") else name
            if _exists(spec, workdir, env) is False:
                missing.append(spec)
    if not missing:
        return ""
    return ("\nwarning: these dependencies do not exist on the npm registry (no such package, or no "
            f"version matches): {', '.join(missing)}. Installing will fail: remove them or use real "
            "packages and versions.")
