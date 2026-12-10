# Progress (update at the end of every milestone)

## Done
- M0 skeleton, config, contracts, secrets — tag m0-done
- M1 model client, rate limiter, retries/fallback, cache, FakeLLM, doctor — tag m1-done
  - includes reasoning-model handling (Groq gpt-oss-120b) and strict doctor ping
- Pre-M2: dependency install step (factory/install.py, doctor runs it), tokens_per_minute window, max_tokens capped to fit tokens_per_minute (min 512) with ContextTooLargeForProvider for the agent loop to trim and retry (SPEC §9.1, §23.3)
- M2 tools, sandbox, native agent loop — NOT yet committed/tagged (calling script tags)
  - sandbox/paths.py (path policy §10.1), sandbox/commands.py dangerous-command check (§10.2)
  - tools/ (fs, edit, search, run, diff, request_dependency stub, registry + §8.4 matrix, context)
  - engines/native.py (agent loop §8.2), engines/prompts.py (Jinja2 StrictUndefined + common blocks §8.3)
  - AgentJob gained transcript_path (optional); NativeEngine takes a context_factory
  - Tests: test_paths, test_commands, test_edit, test_tools, test_native_engine, test_prompts (test_env already existed). All 495 pass (`uv run pytest -q`), no network calls.
- Decisions beyond SPEC are recorded in SPEC.md §23.1 (M0), §23.2 (M1), §23.3 (pre-M2), §23.4 (M2)

## M2 fresh-eyes review (second session)
Reviewed the uncommitted M2 work against BUILD_PLAN M2 and SPEC §8.1–8.4, §10.1–10.3a, §21.
Verdict: faithful to SPEC. Permission matrix (§8.4), path policy (§10.1), command
policy (§10.2) and the native loop (§8.2) all match; every §21/BUILD_PLAN attack-case
test is present and green.
- **Fixed one safety hole (blocking):** `tools/search.py` grepped the whole workdir
  and returned matching lines from **non-hidden secret files** (`secrets.env`, `*.pem`,
  `id_rsa`, …) — contents that `read_file` is forbidden to return under §10.1. ripgrep
  skips hidden files (`.env`, `.ssh/`, `.git/`) by default, so `.env` was safe, but the
  non-hidden ones leaked. Reproduced, then added `--iglob !<pattern>` exclusions mirroring
  `sandbox.paths.is_secret_file`, placed after any caller glob so a `*.pem`-style caller
  glob cannot re-admit a secret. Added `test_search_never_returns_secret_file_contents`
  and `test_search_secret_exclusion_survives_a_caller_glob` in `tests/test_tools.py`.
- No other blocking items found. `uv run pytest` → 497 passed.

## Pending small items (do before or during M2)
- [x] Dependency install step: commands.json `install` from lockfiles, run once per run on the factory clone by orchestrator code, node_modules/.venv symlinked into worktrees, shared package caches under <home>/caches via sandbox/env.py. Update SPEC §6.2, §10.3, §11.6, §12 + tests. Done: factory/install.py, detect_install, doctor runs it; orchestrator wiring in M4 (SPEC §10.5, §23.3).
- [ ] rg fallback: tools/search.py falls back to `git grep -n -I -E` when rg is missing. (Skipped: rg is installed.)
- [x] Rate limiter: add tokens_per_minute per provider (Groq free = 8K TPM). Done: TokenWindow in llm/ratelimit.py (SPEC §7, §9.1, §23.3).

## Next
- M3 gates (commit-before-gate, ratchet, integrity, secrets), on Opus.
- Then order: M4, M7, M5, M12, M6, M8 (see BUILD_PLAN.md "Order and schedule").

## For the human to check (M2)
- Read `factory/sandbox/paths.py` and `factory/tools/run.py` line by line (BUILD_PLAN M2 "Check it yourself") and try to break them. Also read SPEC §10.3a for what local mode protects.
- Decision beyond SPEC: `ToolContext` + `NativeEngine(context_factory)` is the wiring point M4 must use — the orchestrator/stations build a `ToolContext` per job (commands.json, scrubbed env, diff base, dependency handler, event writer) and pass a factory to the engine.
- `request_dependency` is a stub calling an injectable handler; the real §10.5 install happens when M4 wires the handler.
- The commands.json danger check (`sandbox/commands.validate_commands`) exists but is not yet called anywhere — M4 preflight must call it when validating commands.json.
- Review fix: `tools/search.py` now excludes secret-file patterns from the grep (see M2 review above). `list_files` still shows secret-file **names** (not contents), which is acceptable — reads remain blocked.

## Working method (per milestone)
1. Plan mode, paste the milestone prompt from BUILD_PLAN.md, check the plan.
2. Build; ask for pytest output + list of deviations from SPEC.
3. /clear, fresh-eyes review of `git diff` against BUILD_PLAN + SPEC; fix chosen items.
4. Do the "Check it yourself" step.
5. git add -A && git commit -m "M<#>: <name>" && git tag m<#>-done && git push --tags origin main
6. Update this file.

## Environment
- Ubuntu laptop. IPv4 preferred via /etc/gai.conf (IPv6 TLS was being reset).
- Keys in ~/.config/factory/secrets.env (FACTORY_GROQ_KEY). Load per terminal:
  set -a; source ~/.config/factory/secrets.env; set +a
- factory.yaml is local and gitignored: one Groq provider, model gptoss = openai/gpt-oss-120b, no roles block.
- Groq free limits for gpt-oss-120b: 30 req/min, 1K req/day, 8K tokens/min, 200K tokens/day.
- Use `uv sync --extra dev`; run tests with `uv run pytest -q`.
