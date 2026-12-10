"""Subprocess environment (SPEC §10.3).

Built from an allowlist, so API keys, GitHub tokens and anything else in the
operator's environment never reach a repo's build scripts or tests.
"""

import os
from collections.abc import Mapping
from pathlib import Path

PASS_THROUGH = ("PATH", "LANG", "LC_ALL")
PASS_IF_SET = ("JAVA_HOME", "GOPATH", "NODE_OPTIONS")


def scrubbed_env(
    sandbox_home: Path,
    extra: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Allowlisted env with HOME set to ``sandbox_home`` (created if missing).
    ``extra`` holds adapter variables (e.g. JEST_JUNIT_OUTPUT_DIR)."""
    source = os.environ if source is None else source
    Path(sandbox_home).mkdir(parents=True, exist_ok=True)
    env = {name: source[name] for name in PASS_THROUGH + PASS_IF_SET if source.get(name)}
    env.update({"HOME": str(sandbox_home), "TERM": "dumb", "CI": "true"})
    if extra:
        env.update(extra)
    return env
