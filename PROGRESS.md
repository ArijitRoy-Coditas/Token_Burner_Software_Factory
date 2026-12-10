# Progress (update at the end of every milestone)

## Done
- M0 skeleton, config, contracts, secrets — tag m0-done
- M1 model client, rate limiter, retries/fallback, cache, FakeLLM, doctor — tag m1-done
  - includes reasoning-model handling (Groq gpt-oss-120b) and strict doctor ping
- Pre-M2: dependency install step (factory/install.py, doctor runs it), tokens_per_minute window, max_tokens capped to fit tokens_per_minute (min 512) with ContextTooLargeForProvider for the agent loop to trim and retry (SPEC §9.1, §23.3)
- Decisions beyond SPEC are recorded in SPEC.md §23.1 (M0), §23.2 (M1) and §23.3 (pre-M2 items)

## Pending small items (do before or during M2)
- [x] Dependency install step: commands.json `install` from lockfiles, run once per run on the factory clone by orchestrator code, node_modules/.venv symlinked into worktrees, shared package caches under <home>/caches via sandbox/env.py. Update SPEC §6.2, §10.3, §11.6, §12 + tests. Done: factory/install.py, detect_install, doctor runs it; orchestrator wiring in M4 (SPEC §10.5, §23.3).
- [ ] rg fallback: tools/search.py falls back to `git grep -n -I -E` when rg is missing. (Skipped: rg is installed.)
- [x] Rate limiter: add tokens_per_minute per provider (Groq free = 8K TPM). Done: TokenWindow in llm/ratelimit.py (SPEC §7, §9.1, §23.3).

## Next
- M2 tools, sandbox, native agent loop (prompt in BUILD_PLAN.md), on Opus.
- Then order: M3, M4, M7, M5, M12, M6, M8 (see BUILD_PLAN.md "Order and schedule").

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
