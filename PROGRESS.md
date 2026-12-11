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
- Decisions beyond SPEC are recorded in SPEC.md §23.1 (M0), §23.2 (M1), §23.3 (pre-M2), §23.4 (M2), §23.5 (M3)
- M3 gates (commit-before-gate, ratchet, integrity, secrets) — NOT yet committed/tagged (calling script tags)
  - gates/runner.py (M1 detection) extended: write_test_commands (adapter owns test/test_single),
    run_build/run_lint/run_tests, JUnit XML + go-json + jest-json parsing to classname::name ids,
    generic failure-count fallback, record_baseline (reusable for the baseline station) → baseline.json (§11.2, §11.6)
  - gates/ratchet.py: build/lint/test ratchet, baseline subset + new-tests-pass, one flaky re-run, generic fallback (§11.2)
  - gates/integrity.py: git plumbing (reused by secrets/task_gate) + §11.3 checks (removed test lines, skip markers,
    deleted test files, always-deny paths, package.json scripts, manifest dependency changes for js/py, best-effort pom/gradle)
  - gates/secrets.py: scans only changed files copied to a temp dir; gitleaks if present else shared SECRET_PATTERNS (§11.4)
  - gates/task_gate.py: commit-before-gate, checks in order → gate.json + concise feedback_for_builder (§6.8, §11.1);
    StandardsCheck hook + EventSink for M12/M4 wiring
  - models.py: Finding, GateCheck, InstalledDependency, GateResult, Baseline (§6.8, §11.2)
  - Tests (§21): test_integrity.py (incl. jest.config edit + it.skip + pyproject pytest config), test_ratchet.py (pure),
    test_gate_commit.py (real pytest mini-repos, green + red-at-baseline), test_runner_parse.py (jest/vitest/maven/go
    fixture parsing). All 549 pass (`uv run pytest`), no network / no model APIs.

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

## M3 fresh-eyes review (second session)
Reviewed the uncommitted M3 work against BUILD_PLAN M3 and SPEC §11.1–11.4, §11.6,
§6.8, §21. Verdict: faithful to SPEC — runner adapters, baseline, ratchet, task gate
(commit-before-gate), integrity and secrets all match, and every §21/BUILD_PLAN M3
attack-case test is present and green. Fixed two safety holes in `gates/integrity.py`
(§11.3, safety-critical); both let a builder disable tests without tripping the gate.
- **Rename-a-test-out-of-the-test-set (blocking).** `mv tests/test_foo.py tests/foo_disabled.py`
  drops the file from collection as surely as deleting it, but git reports a *rename* (R),
  so the `status == "D"` deleted-test check never fired. The ratchet only catches this if
  the test was *passing* at baseline — a red-at-baseline test could be hidden with no trace.
  Now a rename whose old path was a test file and whose new path is not counts as
  `deleted_test_file`. Also tightened the removed-line check to require the file to have
  been a test *at base* (`was_test`), so renaming a non-test file *into* a test name is no
  longer misread as "lines removed from a test".
- **Module-level `pytestmark = pytest.mark.skip` (blocking).** The skip-marker regex required
  a literal `@`, so a whole module could be disabled with `pytestmark = pytest.mark.skip`
  (or `skipif`, or a list form) and the gate passed. Broadened the pytest alternative to
  `\bpytest\.mark\.skip` (covers the decorator, the module guard, list forms, and `skipif`
  via the `skip` prefix).
- Added tests in `tests/test_integrity.py`: rename-out-of-test-set, rename test→test allowed,
  rename nontest→test is not a removed-line, module `pytestmark` skip, `skipif` decorator, and
  a guard that the lockfile/manifest exemption never licenses a CI-workflow edit. 549 → 555
  passed (`uv run pytest`), no network / no model APIs.
- No other blocking items. The gate-ordering trade (§23.5, runs all checks instead of stopping
  at the first failure) and the coarse lockfile exemption (§23.5) were reviewed and left as-is;
  both are already recorded and flagged for the human.

## Pending small items (do before or during M2)
- [x] Dependency install step: commands.json `install` from lockfiles, run once per run on the factory clone by orchestrator code, node_modules/.venv symlinked into worktrees, shared package caches under <home>/caches via sandbox/env.py. Update SPEC §6.2, §10.3, §11.6, §12 + tests. Done: factory/install.py, detect_install, doctor runs it; orchestrator wiring in M4 (SPEC §10.5, §23.3).
- [ ] rg fallback: tools/search.py falls back to `git grep -n -I -E` when rg is missing. (Skipped: rg is installed.)
- [x] Rate limiter: add tokens_per_minute per provider (Groq free = 8K TPM). Done: TokenWindow in llm/ratelimit.py (SPEC §7, §9.1, §23.3).

## Next
- M4 thin slice end to end (first working factory). The M3 wiring points M4 must use:
  - the baseline station calls `gates/runner.record_baseline(commands, RunEnv(...))` after the install step and writes `baseline.json`.
  - the Mapper (code part) calls `gates/runner.write_test_commands(commands)` so `test`/`test_single` come from the adapter, not the Mapper.
  - the build loop builds a `GateContext` per builder run (worktree, task base commit, commands, baseline, scrubbed env,
    limits, `dependencies_requested`, an `EventSink`, and later a `standards_check`) and calls `run_task_gate(ctx, msg)`.
  - preflight should call `sandbox/commands.validate_commands` on commands.json (still unwired, noted since M2).
- Then order: M7, M5, M12, M6, M8 (see BUILD_PLAN.md "Order and schedule").

## For the human to check (M3)
- BUILD_PLAN M3 "Check it yourself": in a practice repo delete an assertion, add `.skip`, edit `jest.config` to ignore a
  test, then run the task gate. All three must fail it. The equivalent is now asserted in `tests/test_integrity.py`
  (`removed_test_line`, `skip_marker` incl. jest `it.skip`, `protected_path` for jest.config / pytest `test_config`),
  but a real practice-repo run is the real check and needs M4 to drive the gate.
- Deviation worth a glance: the task gate does NOT stop at the first failing check — only a failed integrity check or a
  *regressed* build stop it early; lint/test/ratchet/secrets/standards all still run so the builder gets complete feedback
  in one pass (SPEC §11.1 said "first hard failure"). Recorded in §23.5. Confirm you are happy with that trade.
- Coarse lockfile/pom/gradle dependency exemption: any recorded `request_dependency` exempts any lockfile change and any
  pom/gradle dependency-line change (manifests for js/py are still compared per package name). Recorded in §23.5.
- No real jest mini-repo is exercised (jest/npm not installed, tests stay offline); jest result parsing is covered by
  fixture JUnit/JSON in `tests/test_runner_parse.py`. If you want a live jest gate test, run it where npm is available.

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
