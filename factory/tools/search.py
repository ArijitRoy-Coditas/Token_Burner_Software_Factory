"""search: a ripgrep wrapper (SPEC §8.4).

The pattern and glob are passed to ``rg`` as separate argv items (never through a
shell), so a pattern cannot inject shell syntax. Results are capped at
``search_max_matches`` lines of ``file:line:text``.

Secret files are excluded from the grep so their contents can never surface in a
match: ``read_file`` already refuses them (§10.1, :func:`is_secret_file`), and a
content search must not become a back door around that. ripgrep skips hidden
files (``.env``, ``.ssh/``, ``.git/``) by default; these globs cover the
**non-hidden** secret files (``secrets.env``, ``*.pem``, ``id_rsa`` …) that it
would otherwise read.
"""

import subprocess

from factory.sandbox.paths import resolve_read
from factory.tools.context import ToolContext

RG_TIMEOUT_S = 30.0

# Case-insensitive exclusion globs mirroring sandbox.paths.is_secret_file. Passed
# as `--iglob !<pattern>` so ripgrep never opens these files at all.
_SECRET_EXCLUDE_GLOBS = (
    "*.env", ".env*",  # .env / secrets.env / foo.env
    "*.pem", "*.key", "*.p12", "*.pfx", "*.pkcs12", "*.keystore", "*.jks",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    ".netrc", "_netrc", ".pgpass", ".pypirc", ".npmrc",
    "**/.ssh/**", ".ssh/**",
)


def search(ctx: ToolContext, args: dict[str, object]) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or pattern == "":
        raise ValueError("search needs a non-empty 'pattern'")
    path = args.get("path")
    glob = args.get("glob")
    target = "."
    if isinstance(path, str) and path.strip():
        resolve_read(ctx.workdir, path)  # containment / secret-file check
        target = path
    argv = ["rg", "--line-number", "--no-heading", "--color=never", "--max-count", "200"]
    if isinstance(glob, str) and glob.strip():
        argv += ["--glob", glob]
    # Exclusions come after any caller glob so a positive `*.pem`-style glob cannot
    # re-admit a secret file (ripgrep: the last matching glob wins).
    for excluded in _SECRET_EXCLUDE_GLOBS:
        argv += ["--iglob", f"!{excluded}"]
    argv += ["-e", pattern, "--", target]
    try:
        proc = subprocess.run(
            argv, cwd=ctx.workdir, env=dict(ctx.env), capture_output=True, text=True,
            timeout=RG_TIMEOUT_S, errors="replace",
        )
    except FileNotFoundError:
        return "error: ripgrep (rg) is not installed"
    except subprocess.TimeoutExpired:
        return "error: search timed out"
    if proc.returncode not in (0, 1):  # 1 = no matches, >1 = real error
        return f"error: search failed: {' '.join(proc.stderr.split())[:200]}"
    lines = proc.stdout.splitlines()
    if not lines:
        return "no matches"
    shown = lines[: ctx.search_max_matches]
    out = "\n".join(shown)
    if len(lines) > len(shown):
        out += f"\n… ({len(lines) - len(shown)} more matches not shown)"
    return out
