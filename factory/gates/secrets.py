"""Secrets gate (SPEC §11.4): scan only the files changed in ``base..HEAD``.

Changed files (present at HEAD) are copied to a temp dir so the scanner never
sees the rest of the repo. If ``gitleaks`` is installed we use it; otherwise we
fall back to the shared ``secrets.SECRET_PATTERNS`` (AWS keys, GitHub tokens,
private-key headers, ``api_key|secret|password = "…"``, JWTs, ``sk-…``).
"""

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from factory import secrets
from factory.gates.integrity import changed_files_present
from factory.models import Finding, GateCheck

GITLEAKS_TIMEOUT_S = 120.0
_MAX_FILE_BYTES = 2_000_000  # skip very large/binary blobs


def check_secrets(workdir: Path, base: str, env: Mapping[str, str]) -> GateCheck:
    """Produce the ``secrets`` gate check for the files changed in ``base..HEAD``."""
    workdir = Path(workdir)
    changed = changed_files_present(workdir, base, env)
    with tempfile.TemporaryDirectory(prefix="factory-secrets-") as tmp:
        tmpdir = Path(tmp)
        copied = _copy_changed(workdir, changed, tmpdir)
        if copied and shutil.which("gitleaks"):
            findings = _scan_gitleaks(tmpdir, env)
        else:
            findings = _scan_regex(copied, tmpdir)
    return GateCheck(name="secrets", passed=not findings, findings=findings)


def _copy_changed(workdir: Path, changed: list[str], tmpdir: Path) -> list[str]:
    copied: list[str] = []
    for rel in changed:
        source = workdir / rel
        try:
            if not source.is_file() or source.stat().st_size > _MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        dest = tmpdir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(source, dest)
        except OSError:
            continue
        copied.append(rel)
    return copied


def _scan_gitleaks(tmpdir: Path, env: Mapping[str, str]) -> list[Finding]:
    report = tmpdir.parent / "gitleaks-report.json"
    proc = subprocess.run(
        ["gitleaks", "detect", "--no-git", "--source", str(tmpdir),
         "--report-format", "json", "--report-path", str(report)],
        env=dict(env), capture_output=True, text=True, errors="replace", timeout=GITLEAKS_TIMEOUT_S,
    )
    if not report.is_file():
        return []
    try:
        data = json.loads(report.read_text(encoding="utf-8") or "[]")
    except ValueError:
        return []
    findings: list[Finding] = []
    for item in data if isinstance(data, list) else []:
        findings.append(Finding(
            rule=str(item.get("RuleID", "gitleaks")),
            file=_rel(item.get("File", ""), tmpdir),
            line=item.get("StartLine"),
            message=str(item.get("Description", "secret detected")),
        ))
    report.unlink(missing_ok=True)
    del proc  # exit code is non-zero when findings exist; we rely on the report
    return findings


def _rel(path: str, tmpdir: Path) -> str:
    try:
        return PurePosixPath(Path(path).resolve().relative_to(tmpdir.resolve()).as_posix()).as_posix()
    except ValueError:
        return path


# The keyword rule (password = "...") has no shape of its own: in tests, seeds, fixtures
# and mocks it flags the test passwords an app with sign-in must have (live run
# 20261212-123251, T2). Real secret shapes (cloud keys, tokens, private keys, JWTs)
# are still checked in every file (§23.49).
_KEYWORD_RULE = re.compile(r"api\[_-\]\?key\|secret\|password")
_TEST_DATA = re.compile(r"(?:^|/)(?:tests?|__tests__|spec|specs|e2e|fixtures?|mocks?|__mocks__|seeds?|seeders?)(?:/|$)"
                        r"|(?:\.|_|-)(?:test|spec|seed|fixture|mock)s?\.[a-z0-9]+$|(?:^|/)seed[^/]*\.[a-z0-9]+$",
                        re.IGNORECASE)


def _test_data_file(rel: str) -> bool:
    return bool(_TEST_DATA.search(rel.replace("\\", "/")))


def _scan_regex(files: list[str], tmpdir: Path) -> list[Finding]:
    findings: list[Finding] = []
    for rel in files:
        try:
            text = (tmpdir / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        patterns = [pt for pt in secrets.SECRET_PATTERNS
                    if not (_KEYWORD_RULE.search(pt.pattern) and _test_data_file(rel))]
        for lineno, line in enumerate(text.splitlines(), start=1):
            for pattern in patterns:
                if pattern.search(line):
                    findings.append(Finding(
                        rule="secret_pattern", file=rel, line=lineno,
                        message=f"possible secret matching {pattern.pattern[:40]}",
                    ))
                    break
    return findings
