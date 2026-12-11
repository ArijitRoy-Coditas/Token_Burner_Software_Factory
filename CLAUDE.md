# Instructions for coding agents working on this repo

This repo is a **software factory**: a Python program that runs a team of AI agents to turn a ticket into tested, committed code in another repository. You (Claude Code, Codex or similar) are helping humans **build the factory**. The factory itself will later run on other, free models.

## Source of truth

- `REQUIREMENTS.md`: what the factory must do (FR/NFR/AC ids).
- `SPEC.md`: how it is built. Follow it exactly. If you must change an interface or contract, update `SPEC.md` in the same change and say so in your summary.
- `BUILD_PLAN.md`: milestones. Implement **only** the milestone you were asked for.
- `ROLE_PROMPTS.md`: drafts for `prompts/*.md`.

## Rules

1. Python 3.11+, type hints everywhere, pydantic v2 models for every file contract (SPEC §6).
2. Every new module gets pytest tests. Safety code (`sandbox/`, `gates/integrity.py`, `gates/ratchet.py`, `vcs/github.py` token handling) must include the attack-case tests in SPEC §21.
3. Only `factory/secrets.py` reads secret values from the environment. Only `llm/client.py`, `vcs/github.py` and `engines/opencode.py` call `secrets.get`; `config.py` uses `secrets.is_set`; log and transcript writers use `secrets.redaction_values()` to redact. Never log secrets.
4. No network calls in tests: use FakeLLM and httpx mocking.
5. Agents inside the factory never run git, never run arbitrary shell (commands run via `shlex.split`, never `shell=True`), never touch CI or test configuration. Don't add shortcuts that bypass `tools/registry.py` or `sandbox/`. Be honest about limits: local mode is not isolation from malicious code (SPEC §10.3a).
6. Keep functions small and files focused; match the layout in SPEC §3.
7. Every loop must have a budget from `factory.yaml` `limits`.
8. Write files atomically for state (`runstore.py`).
9. Run `pytest` before finishing. Report what you implemented, what you skipped, and any SPEC deviations.

## Commands

```
uv sync --extra dev   # or: pip install -e ".[dev]"
pytest -q
factory doctor --repo <path>
factory run --ticket <file> --repo <path>
factory eval --label <name>
uv run --env-file .env factory dashboard                       # port from FACTORY_DASHBOARD_PORT in .env (default 8765)
npm --prefix frontend ci && npm --prefix frontend run build   # dashboard UI (React) → factory/dashboard/static/
npm --prefix frontend run dev                                  # UI with hot reload, proxies to the dashboard port
```

## Start of every session
Read PROGRESS.md first. Update it at the end of every milestone.
