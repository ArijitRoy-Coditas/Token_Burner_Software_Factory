# Progress (update at the end of every milestone)

## HANDOFF — 12 Dec 2026 (read this first on another laptop)

**Goal of this session:** test the factory on a real, open, easy GitHub issue it had never seen, to judge our chances.
Issue: [lumen482/sysguard#80](https://github.com/lumen482/sysguard/issues/80) "Show threshold defaults in --help"
(small pure-Python CLI repo, 52 files, 284 tests, numbered acceptance criteria). Model: Nemotron 3.5 Super 120B on
NVIDIA's free endpoint, config `factory.nvidia-qa.example.yaml` (unchanged). Branch `buildathon/readiness-dec11`.

**Result: run 5 `20261212-084950-docs-good-fi-a7cb` = done.** Every task gated and merged; 290/290 tests; QA passed the
behaviour criterion from `python -m sysguard --help`; 58 model calls, ~503 K tokens in, $0. The delivered diff
(`sysguard/cli.py` 6 `help=` strings in the issue's exact format `(finite 0 < N <= 100; default …)` + a parametrized
test in `tests/test_help_checks.py`) is what a maintainer asked for. One review nit: the constants are floats, so
help prints `default 20.0`, where the issue's example says `default 20`.

**Runs 1–4 failed, each on a different factory gap; all fixed in this commit (SPEC §23.40–§23.43):**
1. §23.40 Mapper never finished (630 reads, made-up line ranges): agent loop now caps calls per reply (8), refuses
   re-reads, caps Mapper at 25 files, warns 2 steps before the limit, last step offers only finish.
   New `limits` keys: `agent_max_calls_per_step`, `mapper_max_files_read`.
2. §23.41 Baseline 0 passing: a Python repo without `.venv` had no PYTHONPATH (`import sysguard` failed). Now any
   repo with pyproject.toml/setup.py/setup.cfg gets it.
3. §23.42 Analyst quotes rejected 3× for dropping GitHub markdown (backticks, links): exact span is restored.
4. §23.43 QA could not test a CLI: new QA tool `run_command` (project's own program only: `python -m <module>`,
   `python <file>.py`, `node <file>`; no -c, no test runners). Criteria "about the change, not behaviour"
   (test-first, which files changed, suite green) are left to gates/review when their statement says so
   (`CHANGE_WORDS`) and QA passed ≥1 behaviour criterion. Verdict turn shows long outputs (16 K budget).
   Run 5 ran on the earlier count-based rule and still passed via the bug lifecycle ("not a bug" agreed);
   the final wording rule (in this commit) is tested offline but NOT yet run live.

Tests: 1,170 pass (`uv run pytest -q -o addopts=""`). New: tests/test_engine_bounds.py, tests/test_qa_cli.py,
+2 in test_env.py, +2 in test_analyst_json_fields.py.

**Run data is local to the first laptop** (`.factory/nvidia-qa/runs/`, gitignored). To reproduce on any laptop:
```
gh repo clone lumen482/sysguard /tmp/sysguard
gh issue view 80 -R lumen482/sysguard --json title,body -q '"# "+.title+"\n\n"+.body' > /tmp/sysguard-80.md
uv run --frozen factory doctor --config factory.nvidia-qa.example.yaml --repo /tmp/sysguard
uv run --frozen factory run --config factory.nvidia-qa.example.yaml --repo /tmp/sysguard --ticket /tmp/sysguard-80.md --no-dashboard
```
Needs `FACTORY_NVIDIA_KEY` in `~/.config/factory/secrets.env` (RUNBOOK.md "teammate" section). The dashboard must
use the same `--config` as the run, or it reads another `home:` and shows no runs.

**Later (12 Dec, uncommitted): SPEC §23.44.** Mini HRMS run `20261212-102841` failed at the Analyst: quotes joined exact
sentences from different places of the ticket and the substring check rejected them 3×. A `source_quote` may now be exact
excerpts joined by ` … `; code inserts the gaps itself and the repair message names the part that is wrong. Replay:
all 3 attempts pass. 1,177 tests pass.

**Later (12 Dec, uncommitted): operator request — ask instead of assume, GitHub, Node/React/Postgres (SPEC §23.45–§23.47).**
- §23.45 Questions: the Analyst now returns `questions` (a list) when a choice changes behaviour; they are posted
  together (terminal bell + dashboard cards), answered in any order, and applied: a non-default answer has the
  Analyst rewrite spec and criteria; spec.md always ends with `## Clarifications`. `clarifications.json` makes it
  resume-safe. Before this, the single `blocking_question` answer was only written to decisions.md (never applied).
- §23.46 GitHub (part of M10): `vcs/github.py`, `factory setup-repo`, `run --repo owner/repo|URL`, `run --issue N|URL`,
  doctor check. Token: configured env → GH_TOKEN/GITHUB_TOKEN → `gh auth token`. Fork + clone into
  `<home>/sources/`, push the run branch after each merged task, PR at the end (`github.pr_target`). Not built: CI
  wait/CI-fix loop, auto-merge. **`gh` is not installed on this laptop**: `sudo apt install gh && gh auth login`.
- §23.47 Node/React/Postgres: per-folder installs (`server/`, `client/` …) and nested `node_modules` links;
  `sandbox.pass_env` / `sandbox.env` for DATABASE_URL etc.; doctor/preflight `project env` + `postgres` checks;
  Builder/Mapper prompt hints. Checked for real on a server/client repo with `pg` (npm, local Postgres 16):
  install, worktree link, `npm test` with DATABASE_URL, doctor all as expected.
- Tests: tests/test_clarifications.py (6), tests/test_github.py (31), tests/test_node_postgres.py (16); updated
  test_config (GitHub token no longer a config error), test_doctor, test_install (exclude line).
- §23.48 (user: "focus on the factory solving the problem", no more test-writing): `commands.json.setup` (the
  repo's migration; run before every test run and before QA starts the app; Builder can `run` it); `node --test`
  failure counts; Builder new-project JS layout (one root package.json, PORT, idempotent schema); QA treats a React
  SPA's UI content as not_testable instead of filing false bugs; package.json: new non-hook scripts allowed;
  `request_dependency` `folder` for server/ client/; `factory.nodepg.example.yaml` = today's config.
- §23.49 contest-day requirements (slides + reporting guide): push to `main` with a trail commit (factory-logs/,
  FACTORY.md), `--create-repo`, Factory Floor reporter (`floor.url` on the day, token FACTORY_FLOOR_TOKEN in
  secrets.env), `--watch-issues` for new stories, relative test ids (Jest absolute-path bug), package agent rules
  (e.g. the UI kit's agents/llms.txt) in repo_map. Environment: gh 2.107 in ~/.local/bin, Node 22.24 + pnpm 10.34
  via nvm (default still 20: put ~/.nvm/versions/node/v22.24.0/bin first on PATH for runs).
- Live: Mini HRMS from scratch on the operator's GitHub account (repo mini-hrms) (run 20261212-113629), push to main.

**Later (12 Dec, ~14:45): reviews that judge the code, not invent it (SPEC §23.51–§23.52).** Mini HRMS T2 failed on
reviews, not code: an invented `ReferenceError`, a demand to remove the ticket's seed passwords (the builder obeyed and
broke the tests' logins), new complaints each round on unchanged code. The reviewer ran on `coder`. Now: every
blocking issue must quote a line that code finds in the file, on this task's added lines (from round 2: raised
before or on code changed since); otherwise it becomes a P2 note. Priorities P0 (blocks) / P1 (suggestion to the
builder) / P2 (note). Previous round's issues are shown in round 2. Calibration examples in prompts/reviewer.md.
Contest config: `reviewer: model: super120`. Tests: tests/test_review_grounding.py (15). e2e test helper sets
`max_questions: 0` (since §23.45 the FakeLLM e2e tests waited 10 real minutes per run).
Open: a bigger (~550B) model for analyst/planner/reviewer on a third NVIDIA key, pending the contest's model-size
rule (PROGRESS mentions a ≤120B cap) and the model id. The test database is not reset between gate runs
(T2's tests passed against stale seed rows).

**Next, in order:**
0. `sudo apt install gh && gh auth login`; run with `--config factory.nodepg.example.yaml`;
   `factory doctor --repo <setup-repo path>` on the contest repo; add the repo's `.env.example` names to
   `sandbox.pass_env` and DATABASE_URL to secrets.env.
1. Rerun sysguard#80 once on this commit to confirm the wording rule passes QA in one cycle (no bug round).
2. Medium issue next: [akshaysharma1088/dataranger#169](https://github.com/akshaysharma1088/dataranger/issues/169)
   (read `.jsonl` in 3–4 files, DuckDB, 17 MB repo) — tests multi-file changes and bigger context.
3. Rate limit is a contest risk: run 4 died on NVIDIA HTTP 429 (30 req/min free key, no fallback). Consider a
   second key/provider as fallback (≤120B model cap) and cutting wasted bug-loop calls.
4. Not done: the Reviewer is not told which criteria QA left to it; fix tasks that change nothing still cost a
   full cycle (run 3 spent ~370 K tokens that way).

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

- M4 thin slice end to end (first working factory) — NOT yet committed/tagged (calling script tags)
  - prompts/*.md for mapper, analyst, planner, builder (verbatim from ROLE_PROMPTS.md).
  - vcs/base.py (VCS protocol + ChecksResult), vcs/local.py (LocalVCS: git clone --local + run branch, no-op push/PR/CI).
  - budgets.py (§10.6: run tokens + minutes, 80% warn / 100% stop).
  - questions.py (§16: ask → poll answers.jsonl → default-on-timeout; CLI `answer` writes answers.jsonl).
  - reporting/summary.py (decisions.md append-only, summary.md §6.13, per-role cost from events).
  - stations/agents.py (shared run_role: render prompt, run NativeEngine with a per-job ToolContext, station-level
    repair loop for source_quote §6.3 / validate_plan §6.5).
  - stations/intake.py, mapper.py, baseline.py, analyst.py, planner.py, builder.py (+dependencies.py), integrate.py.
  - orchestrator.py: §5.3 state machine, single state writer, resume (skip stations whose outputs validate;
    running→pending, approved→merge next), STOP handling, budget/stuck_on, phase_change events.
  - cli.py: `run` (--ticket/--repo or --resume), `answer`, `stop` wired.
  - Decisions beyond SPEC recorded in SPEC.md §23.6 (scope, task-branch naming fix, resume-keeps-phase,
    inputs.json sidecar, station-level repairs, Mapper danger check, request_dependency handler, LocalVCS).
  - Tests: test_e2e_fake.py (full run on a pytest fixture repo with FakeLLM, ~2 s, real gates/worktrees/merge),
    test_resume.py (stop before building → resume to done without redoing stations), test_m4_units.py
    (budgets, questions, LocalVCS, summary, helpers). All 565 pass (`uv run pytest`), no network / no model APIs.
  - Fresh-eyes review fixed B1–B5 and added the B6 tests (see "M4 fresh-eyes review" below); 629 pass.

- M7 status reporter, control screen, run report, questions — NOT yet committed/tagged
  - Built in the requested order: run report → `factory report` → dashboard + New run → status reporter → questions/escalation.
  - reporting/report.py (§6.14): station timeline from phase_change events (stop/kill gaps excluded via the new
    `resumed` event), tokens/calls per station and role, loop counts, totals, "Where did it go" (3 slowest stations,
    3 most token-heavy roles, tasks with >2 builder runs), compare rows. `report.json` written at done/failed/stop
    and by `factory report <id> [--compare id ...]`.
  - dashboard/ (§15): FastAPI + index.html (live, 3 s poll, Stop, copyable resume, question cards, screenshots,
    run picker, New run form) + report.html. Binds 127.0.0.1; loopback Host on every request; POSTs need a loopback
    client, matching Origin, JSON. New run checks API key env vars first ("FACTORY_GROQ_KEY is not set in the
    terminal that started the dashboard"), offers "Create new project here" only for a missing/empty folder
    (git init + empty initial commit; never a folder with files), starts `factory run --run-id-file …` detached.
  - reporting/status.py (§14): exact AC-15.1 format; thread reports at start, every `status.every_seconds`, and at end.
  - questions.py + orchestrator (§16): question/answer events, `max_questions` cap, answers only to open questions
    (option names normalised), escalation when all models fail (keep waiting: ping every 2 min ≤ 15 min; stop now:
    resumable stop). NativeEngine now re-raises `ModelUnavailable`.
  - CLI: `status`, `report`, `dashboard [--run]` (now optional), `run` starts status thread + background dashboard.
  - SPEC §4, §6.14, §14, §15, §16, §19, §21, §23.7 and REQUIREMENTS AC-16.4–16.6 updated.
  - Tests: test_report, test_dashboard, test_status, test_questions, test_escalation. 629 → 696 passed
    (`uv run pytest -q -o addopts=""`), no network / no model APIs / no real server.

- M7.5 dashboard layout + Models page — NOT yet committed/tagged
  - Hamburger side panel (static/shell.js + shell.css, both pages): Live view, New run, Run report, Models, run list
    with phase badge and date. New run and Models are hash views of index.html. Checked at phone and desktop width.
  - Models page (dashboard/models_api.py): add/update provider from presets (OpenRouter, Groq, NVIDIA NIM, xAI,
    Custom) + models, per-model Test (the doctor ping), default/fallbacks/per-role choices. Saves validate a
    candidate with load_config, keep factory.yaml.bak, then replace atomically. Existing Groq/gptoss shows as set.
  - Keys: only in ~/.config/factory/secrets.env (mode 600, dir 700) via secrets.save_key; factory.yaml holds the env
    var name; responses show "set, ends in …xxxx"; 422 errors never echo bodies; dashboard loads the file at start,
    before each New run and after saves, and passes keys to `factory run` children (secrets.child_env).
  - SPEC §10.3, §15 (Layout, Models), §21, §23.8 and REQUIREMENTS AC-16.7 updated.
  - Tests: test_models_page.py (26). 696 → 722 passed (`uv run pytest -q -o addopts=""`).

- First real run fixes (Groq gpt-oss-120b; SPEC §23.9) — NOT yet committed/tagged
  - llm/client.py: only connection errors, timeouts, 429, 5xx fall back / escalate. Other 4xx, missing key, context
    still too long → `ModelCallFailed` (no fallback, never escalated). Groq "tool call validation failed" /
    `tool_use_failed` → `ToolCallRejected` with the provider's message.
  - engines/native.py: a rejected tool call costs a step and is retried once with Groq's error text as a user
    message (twice in a row → job error); other `ModelCallFailed` → job error. Repeats: identical consecutive call
    is not run, identical consecutive result is replaced, both answer "You already have this result; use it or
    finish."; the 4th repeat ends the job.
  - tools/registry.py `relax_schema`: no minimum/maximum/enum/length/pattern/additionalProperties:false in any
    schema sent (tools and finish); limits kept as description text; fs tools clamp and say "(depth clamped to 3)".
  - stations/mapper.py: empty project (no tracked files except README/.gitignore) → deterministic repo map, no model.
  - dashboard: `GET /api/repo-check` + debounced (400 ms) check in the New run form (new project pre-ticked /
    "existing repo, N files" / error before Start); git runs with core.fsmonitor forced off.
  - Tests: test_provider_errors.py (28), new repo-check tests in test_dashboard.py, updated test_llm_client.py
    (4xx never falls back, Groq 400 → ToolCallRejected, outage+bad reply ≠ unavailable). 722 → 760 passed.

- Models page: edit, delete, fetch models, test on save (SPEC §15 Models, §23.10) — NOT yet committed/tagged
  - Provider "Edit" loads it into the form (name fixed, empty key = keep); model rows edit inline (id, name, context;
    a rename follows default/fallbacks/roles). Only changed/new rows are sent.
  - Delete model / provider: 409 naming each use (default, fallback, role) so it can be changed first; in-page
    confirm; provider delete can remove its key from secrets.env (`secrets.remove_key`, ticked by default; kept if
    another provider shares the env var).
  - "Fetch models": `LLMClient.list_models` (GET <base_url>/models, key only in the header), searchable list;
    clicking an id fills the form. Provider errors shown as redacted text.
  - Test on save: new/changed models (all of a provider's models after a key change) are tested one at a time;
    `last_test` kept in the dashboard process; failed models are marked ✗ and picking one for default/fallback/role
    shows a warning (save still allowed).
  - Tests: tests/test_models_edit.py (28). 760 → 788 passed (`uv run pytest -q -o addopts=""`). Checked in the
    browser against a scratch config with a fake client (desktop + phone width).

- Dashboard port fix (SPEC §23.11) — NOT yet committed: "port 8765 is busy" after a stop (TIME_WAIT, no listener).
  `bind_socket` (SO_REUSEADDR) is used by `port_free` and is the socket uvicorn serves on. Tests:
  tests/test_dashboard_port.py (4). 788 → 792 passed.

- gpt-oss made-up tool names + copy events (SPEC §23.12) — branch `fix/gptoss-commentary-and-copy-events`, NOT yet committed
  - Run 20261211-125716 failed in the Analyst: Groq rejected calls to 'commentary'/'json' (not real tools) twice in a row.
    The rejection note now names the real tools and says to use finish; the job ends on the 3rd rejection in a row.
  - Dashboard Events card: "Copy shown" / "Copy all" (full detail, clipboard fallback). Checked in the browser pane.
  - Tests: test_provider_errors.py (+1, 1 updated), test_dashboard.py (+1). 792 → 794 passed.

- Analyst never finished on gpt-oss (SPEC §23.13) — same branch, NOT yet committed
  - Run 20261211-140029 failed after 7 rejections: Groq checked finish's `required` fields itself, then "Parsing failed".
  - finish schema sent without `required` (our pydantic check names missing fields); missing AC ids filled by code;
    Groq `failed_generation` is checked by our code as a finish call; `output_parse_failed` is a rejected tool call.
  - Tests: tests/test_finish_salvage.py (18), test_llm_client.py (+1 assert). 794 → 812 passed.

- Resume from the dashboard + run lock + CLI keys (SPEC §23.14) — same branch, NOT yet committed
  - Resume button on the live view (stopped/killed runs; not done/failed); POST /api/resume; /api/state has `live`.
  - runs/<id>/run.lock (flock): never two processes on one run; resume of a live run is refused.
  - `factory run` etc. read ~/.config/factory/secrets.env themselves (no `source` needed).
  - Checked live: interrupted run 20261211-140908 and resumed it with the button; CLI resume then refused (live).
  - Tests: tests/test_run_lock.py (12), page-script syntax check (2). 812 → 826 passed.

- Builder unstuck + Agent activity view (SPEC §23.15) — same branch, NOT yet committed
  - T1 never finished: `.git` listed, `run` offered with no commands set, gpt-oss `repo_browser.*` names denied.
  - No `run` tool/prompt step without runnable commands; `.git` hidden; `repo_browser.*`/`functions.*` mapped.
  - Transcripts carry ts, model and the model's reasoning; dashboard "Agent activity" shows the live agent.
  - Run 20261211-140908 interrupted again (T1 at 3 of 5 builder runs) so it stays resumable with the fixes.
  - Tests: tests/test_agent_activity.py (25). 826 → 851 passed.
  - For the human: factory.yaml uses gptoss for every role (no `roles:`, no fallbacks); nv-kimi and gptoss20 answer.

- Never lose uncommitted work; hand code back (SPEC §23.16, §12, §13) — same branch, NOT yet committed
  - Checkpoint commit on the task branch after every write_file/edit_file/request_dependency and each builder run.
  - Resume continues the task branch (leftover files committed first) instead of deleting it; failed tasks keep
    their branch; retries are told which files are already saved; builder prompt feedback header reworded.
  - LocalVCS.push fetches factory/<run_id> into the source repo after each merge and at the end; summary names it.
  - Tests: tests/test_checkpoints.py (15). 851 → 866 passed.

- Empty project: test command and dependencies (SPEC §23.17, §6.2, §11.3) — same branch
  - commands.json `new_project`; before each gate: re-detect commands in the worktree, install (plain specs only),
    gate with them; before each later task: refresh commands.json + install + baseline at the run-branch HEAD.
  - Integrity: new projects may declare plain dependencies; option lines in requirements flagged in every run.
  - Builder prompt: new project declares deps in requirements.txt (with pytest) / package.json.
  - Checked for real: empty repo → pytest installed, gate ran 1/1, broken code failed the gate.
  - Run 20261211-140908 commands.json marked new_project (backup .bak).
  - Tests: tests/test_new_project.py (17). 866 → 883 passed.
  - NEXT: M5 (Tester, final gate, UI checks, fixer) in a new session.

- Dashboard UI rewritten in React (user request, not a BUILD_PLAN milestone) — branch feature/react-dashboard, merged into main
  - frontend/ (React 19 + TypeScript + Vite, hand-written CSS, light/dark from the OS): Live view, New run, Models,
    Run report; same endpoints, URLs and polling as before. Sidebar always shown ≥ 1024 px, drawer below.
  - Build output factory/dashboard/static/ is gitignored: `npm --prefix frontend ci && npm --prefix frontend run build`.
    Without it `/` and `/report` return 503 with those commands. Wheel ships the build via hatch `artifacts`.
  - app.py: `/` and `/report` serve the one index.html; `DashboardContext.static_dir`. Old index/report/shell files removed.
  - SPEC §3, §15 (Layout), §23.9; CLAUDE.md commands. Test: test_dashboard.py page test rewritten. 723 tests; on this
    Windows machine 695 pass and 28 fail, the same 28 that fail on a clean HEAD checkout (symlinks, POSIX file modes,
    no ripgrep: the suite targets POSIX).
  - Merge with main (SPEC §23.18): main's plain-HTML additions ported to React — Resume button + live state,
    Agent activity (views/AgentActivity.tsx), Copy shown / Copy all events, clipboard fallback; New run checks the
    repo path as you type again (lost in the rewrite). SPEC section renumbered 23.12 → 23.18.
  - Old-page tests now read frontend/src; `test_ui_type_checks` runs tsc. 884 passed on Linux.

- A task's check must check something (SPEC §11.1, §23.19) — branch buildathon/readiness-dec11, NOT yet committed
  - Found: a task whose check was `test`/`build`/`lint` passed the gate and was merged when that command was unset or
    the suite executed 0 tests. Reproduced via `factory run` on an empty project (FakeLLM): gate.json = integrity +
    secrets only, T1 merged, run done.
  - gates/task_gate.py: failing `task_check` row + builder feedback when nothing was checked; new-project hint.
  - Not fixed (noted in §23.19): `test_single` on go with no matching test exits 0; `pytest.importorskip` in a new test.
  - Tests: tests/test_gate_task_check.py (8) + fixture scenario tests/fixtures/fake/e2e_empty.
- Merged run branch checked before `done` (SPEC §11.7, §23.20) — same branch, NOT yet committed
  - Found: `_finalize` only recorded test counts; a later task could undo an earlier task's fix of a red-baseline
    test and the run still ended `done` (FakeLLM `e2e_final`).
  - gates/final_gate.py: ratchet build/lint/tests on repo/ + re-run every merged task's check → final_gate-<n>.json;
    failure → run `failed`. New projects re-detect/install in repo/ without re-recording the baseline.
  - test_tools.py search tests use the machine's PATH (rg in /opt/homebrew/bin was "not installed").
  - Tests: tests/test_final_gate.py (7) + tests/fixtures/fake/e2e_final.
- Independent Tester gate (part of M5; SPEC §23.21) — same branch, NOT yet committed
  - stations/tester.py + prompts/tester.md: hidden tests from spec/acceptance + base commit, before planning,
    stored in runs/<id>/hidden_tests/files/, code-validated, red check in red/.
  - gates/hidden.py + final_gate.py: final gate in a gate/ worktree runs hidden tests after the suite; fails closed.
  - stations/fixer.py + prompts/fixer.md: failed final gate → fix tasks (names + JUnit messages only), at most
    final_gate_max_cycles, else run failed.
  - Not done (rest of M5): UI checks, suspect-test re-check, whole-diff secrets/standards, concurrent tester track.
  - Tests: tests/test_tester_gate.py (4); scenarios e2e_fixer, e2e_no_tester; tester fixtures in every e2e scenario.
  - Self-review (SPEC §23.22): each required AC needs an executed, name-tied, non-skipped hidden test; non-zero
    exit with only passes fails; hidden targets never replace an existing file or go through a symlink; model-facing
    failures give the exception class only (no assertion values). tests/test_tester_gate.py now 12.

- Agent bounds in code (SPEC §23.40) — branch buildathon/readiness-dec11, NOT yet committed
  - First real third-party issue (lumen482/sysguard#80, "show threshold defaults in --help"): run 20261212-021553
    failed in the Mapper (16 steps, 630 read_file calls, 492 K tokens, 3.6 min, no code).
  - engines/native.py: ≤ 8 calls run per reply, no re-read of a result still in context (one more after trimming),
    Mapper ≤ 25 distinct files, steps-left note, finish-only last step. New limits keys
    `agent_max_calls_per_step`, `mapper_max_files_read`.
  - Tests: tests/test_engine_bounds.py (8). 1133 → 1141 passed.
  - Rerun 20261212-081031: Mapper finished in 6 steps, but baseline 0 passing (no .venv → no PYTHONPATH →
    `import sysguard` failed). Stopped it. sandbox/env.py now sets PYTHONPATH for any Python project (§23.41).
    Tests: test_env.py (+2). 1141 → 1143 passed.
  - Same run, Analyst: sound spec but 10–11 quotes rejected 3× for dropping the issue's markdown (backticks, links).
    stations/analyst.py `restore_markdown_quote` copies the literal span when unique (§23.42). Tests: +2.
  - factory.yaml.example gained the two new limits keys (test_config compares it with SPEC §7).
  - Run 20261212-081736: correct change (cli.py help strings + test, 290/290), but run failed: QA could not test
    a CLI (only HTTP / function repr). QA tool `run_command` (project's own program only) and "about the change"
    criteria left to gates when QA passed at least as many (§23.43). Tests: tests/test_qa_cli.py (19). 1145 → 1164.
  - Run 20261212-084024: run_command worked and QA's first finish was right, but evidence-per-criterion repair,
    pytest retries and the 240-char verdict-turn lines turned it into 0/8. Fixed (§23.43 addendum, +5 tests).
  - Run 20261212-084950: QA passed AC-2 from --help, left 3 change criteria; count rule failed it 1 vs 3. Rule now
    keyed on the criterion's wording (CHANGE_WORDS) + at least one pass (§23.43).

## M4 fresh-eyes review (second session)
Reviewed the uncommitted M4 work against BUILD_PLAN M4 and SPEC §5.3, §10.5, §10.6, §11.1, §12, §16, §20, §21.
Happy path was faithful; the failure, resume and safety paths were not. Fixed five blocking items (recorded in
SPEC §23.6 "M4 review fixes") and added the missing tests:
- **B1 station errors crashed the run.** `Orchestrator.run` caught only `RunFailed`; `MapperError` (the designed
  "dangerous commands.json fails the run" path), `MergeError`, `LocalError`, git timeouts escaped as a traceback with
  no `failed` phase or summary. Now any `Exception` ends the run `failed` with an `error` event, decisions line and
  summary; a kill (`KeyboardInterrupt`) stays resumable.
- **B2 merge was not idempotent.** A kill between the squash commit and the state save left the task `approved`;
  resume squashed again, staged nothing and raised `MergeError` on every resume. `merge_task` now finds this run's
  existing `<id>: <title>` factory commit (excluding source history) and returns it, and cleans `repo/` before
  squashing (half-done squash, untracked build leftovers).
- **B3 git hooks ran and commit failures were ignored.** husky (`npm ci` → `prepare`) sets `core.hooksPath` in the
  clone, shared by worktrees; a failing pre-commit hook silently skipped the gate commit, so integrity checked a stale
  HEAD while tests ran on uncommitted files. `run_git` now always passes `-c core.hooksPath=/dev/null`, commits use
  `--no-verify`, and `commit_worktree` raises `GitError` on a failed add/commit.
- **B4 safety hole in `request_dependency`.** `name`/`version` went straight to `npm install`/`pip install`, so
  `--registry=…`, `git+https://…`, `file:…`, `npm:alias`, `-r file` could fetch and run arbitrary install scripts
  outside the named-command policy. Code now accepts only plain registry names and versions, and Python installs
  only into the project `.venv` (refused otherwise — never the system Python).
- **B5 budgets reset on resume.** `Budget` started at 0 tokens and the in-progress task's `builder_runs` was reset,
  so resuming bypassed `run_max_tokens`/`task_max_builder_runs` and overwrote `run-1/` files. Budget is now seeded
  from `state.tokens`; `build_task(prior_runs=…)` continues counting and numbering.
- **B6 tests added.** `test_resume.py` (kill after a builder step; resume never exceeds the run limit; kill after the
  merge commit), `test_e2e_flows.py` (gate fail → retry with feedback; exhausted task → failed + dependent skipped +
  independent merged; two tasks → one commit each; dangerous commands.json → failed + summary), `test_integrate.py`,
  `test_dependencies.py`. Found while writing them: the retry scenario's squash merge failed because run 2 committed
  `__pycache__/` (created by run 1's gate) which `repo/` also had untracked from the baseline — fixed by the B2
  cleanup.
- 565 → 628 passed (`uv run pytest -q`), no network / no model APIs.
- **Not fixed (minor, from the review list):** budget exhaustion doesn't stop mapper/analyst/planner and marks
  remaining tasks `failed`; station-repair attempts' tokens are not accounted; the analyst blocking-question answer is
  never applied (and `max_questions`, question/answer events not done); STOP only checked between tasks; gate commit
  message says `[run after build]` not `[run <n>]`; a failed task's branch is deleted; a no-change builder run can't
  re-trigger the gate; a requested dependency is lost after merge (repo/ is not re-installed); `stuck_on` "last
  builder run" never shows; `spec_excerpt` drops the Goal body; Mapper rules-file read follows symlinks; summary.md /
  repo_map Baseline / inputs.json writes are not atomic; all prompt inputs go in the system prompt.
- **Follow-up (same session):** `git add -A` in commit-before-gate committed test/build artifacts
  (`__pycache__/`, `.pytest_cache/`) when the target repo's `.gitignore` missed them, and a gate's leftover `.pyc`
  could be tested as stale bytecode after a same-size edit within a second. Fixed: the scrubbed env sets
  `PYTHONDONTWRITEBYTECODE=1`, and the gate commit always excludes `__pycache__/`, `.pytest_cache/`, `*.pyc`,
  `node_modules`, `.venv` (SPEC §10.3, §11.6, §23.6). Test: `test_gate_commit.py`. 628 → 629 passed.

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

## M6 lean Reviewer — NOT yet committed
- stations/reviewer.py + prompts/reviewer.md; wired in stations/builder.py `_review_step` between task-gate pass and
  `approved` (SPEC §23.23). Read-only native job in the task worktree, never sees hidden tests, `changes` → bounded
  blocking-issue feedback into the existing builder-run budget, fail closed when a required review cannot run,
  `review_max_rounds: 0` recorded as skipped (not approved by review).
- orchestrator `_build_one`: accounts reviewer tokens via `on_review`, mirrors `review_rounds`, uses `TaskResult.reason`.
- Tests: tests/test_reviewer.py (FakeLLM `e2e_review` rejection → repair → approve; fail-closed, skip, bounded
  feedback, hidden-test boundary).
- Review rounds exhausted without an approving last review fail closed (replaces §12 approved-with-notes).
- Live NVIDIA Nemotron blockers: shared `decode_json_field` (bounded, decoded once, SPEC §23.24) opted in for
  MapperOutput.commands (run 20261211-192959) and AnalystOutput.acceptance / blocking_question "None" (run
  20261211-194808); tests/test_mapper_commands_string.py, tests/test_analyst_json_fields.py.
- Opt-in `nvidia_enable_thinking` per model (SPEC §23.25), official NIM endpoint only; tests/test_nvidia_thinking.py.
- Opt-in compact Tester (`roles.tester.compact`, SPEC §23.26): no tools, one structured finish with test sources,
  validated in memory then written under hidden_tests/files; default protocol unchanged; tests/test_tester_compact.py.
  Not yet tried on a live NVIDIA run.
- Finish-only jobs (SPEC §23.27), from live run 20261211-211020: the inline Reviewer was told to use tools it
  did not have, was denied read_file, and blocked a correct slugify.py as "not found" → nothing merged, all hidden
  tests failed with ModuleNotFoundError. Finish-only prompt notice, kickoff and denial text; inline reviewer prompt;
  `check_grounded_in_patch` repair for blockers that call a patched file missing. tests/test_finish_only_review.py (7).
  1010 passed (`uv run pytest -q -o addopts=""`). Not yet tried on a live run.
- Wrong hidden tests + partial delivery (SPEC §23.28), from live Super 120B run 20261211-224221 (correct clamp
  merged; 2/9 hidden tests wrong → reported failed): Tester rejects imports of names neither spec nor base code
  gives; Fixer may return only suspect_hidden_tests; stations/recheck.py + prompts/tester_recheck.md re-check each
  disputed file once (finish only, exception kind only, never implementation values); new terminal phase `partial`
  (≥1 merged, only hidden_tests failing, ≥1 hidden passing) with an honest `factory (partial)` PR.
  tests/test_disputed_hidden_tests.py (20, incl. e2e_disputed / e2e_disputed_keep). 1032 passed.
- SPEC §23.29: the compact Tester skips the UI-only batch when ui_checks are disabled (Todo run 20261211-231323 failed
  there); the dashboard Live view has a Problem statement card (GET /api/ticket: ticket + acceptance criteria).
  The dashboard bundle was rebuilt with Node 24 (the Mac default 20.10 is too old for Vite/rolldown).
- QA agent (SPEC §11.8, §23.30), opt-in `qa.enabled`: post-build black-box checks per acceptance criterion in the
  gate worktree (start_app/restart_app/http_request/call_function; expectation stated before each action; evidence
  recorded by code; verdicts grounded in it). New final-gate row `qa`; hidden tests gate|advisory|off (default
  advisory). Dashboard QA card (GET /api/qa), summary QA section. tests/test_qa_agent.py (31). 1072 passed.
  Not yet tried live.
- SPEC §23.31: TaskState.reason (specific failure/skip reason); dashboard Tasks 'why' column and click-through task
  card (GET /api/task: plan, builder runs + gates, reviews, own diff stat, problems). Found in live Todo+QA run
  20261211-234650: T1 built everything, T2 changed nothing and failed (open: treat an already-satisfied task as done).
- Bug lifecycle (SPEC §11.9, §23.32): bugs.json; QA files, developer (Fixer) triages accept/not_a_bug/needs_ba,
  QA answers once, BA rules once (final), Builder fixes, QA retests (retest_passed/reopened, max_reopens → wont_fix);
  'not a bug' waives the criterion; dashboard Bugs board. Also: QA observed no longer verbatim (crash evidence
  rejected instead), JSON-string bodies decoded, plan check targets must exist before the task, already-done tasks
  are satisfied. tests/test_bug_lifecycle.py (16), test_plan_test_targets.py (4).
- Live Todo run 20261212-003323 (Super 120B, QA on, hidden tests off): DONE in one pass, 0 fix cycles, ~241K tokens;
  QA 10/10 criteria with 32 recorded actions; T2 'already done by earlier work'. Independently verified: acceptance
  script passes, 17/17 repo tests, stdlib only. Caveat: QA's AC-11 ('tests cover…') pass cites only a GET, since QA
  cannot see tests; criteria about the test suite should be judged by the gate, not QA (open).
- Result page (SPEC §23.34): dashboard #result shows branch/repo/PR, checkout+diff commands, changed files with a
  code/diff viewer, Download .zip, Run app/Stop (delivered app from a preview worktree, QA start rules), proof
  counts. RunState.pr_url. tests/test_result_page.py (7).
- Todo v2 (extend existing code) on Super 120B exposed three factory bugs, each fixed (SPEC §23.36-23.38): the
  identical-result repeat rule killed builders making different edits; QA's fixed --port made a healthy app look
  dead; a full rebuild was the only way past a QA problem. Added `factory recheck` / dashboard Re-check (final gate
  + QA on the existing branch, fresh budget, budget-stopped tasks retried) and a budget note instead of 'stuck on'.
  Run 20261212-013249: delivered 27/28 independent checks (PATCH due_date null rejected; QA missed it), v1 regression
  passed, partial because T7's review hit the budget.
- Re-check live on 20261212-013249: re-check 1 rebuilt budget-stopped T7 (67/67 tests, ~845K tokens) but QA ran out
  of steps; re-check 2 ended DONE for ~67K tokens (QA 19/19). Independent: 27/28 (PATCH/POST due_date null -> 400;
  QA saw it, expected 201, dropped it). Fixed: QA verdict turn from evidence, steps 3/criterion, contradicting
  evidence must be judged (SPEC §23.39). Open: re-check is refused for 'done' runs.
- Left for later M6: uninstall of a rejected dependency, `in_review`/`changes_requested` states in state.json.

## Pending small items (do before or during M2)
- [x] Dependency install step: commands.json `install` from lockfiles, run once per run on the factory clone by orchestrator code, node_modules/.venv symlinked into worktrees, shared package caches under <home>/caches via sandbox/env.py. Update SPEC §6.2, §10.3, §11.6, §12 + tests. Done: factory/install.py, detect_install, doctor runs it; orchestrator wiring in M4 (SPEC §10.5, §23.3).
- [ ] rg fallback: tools/search.py falls back to `git grep -n -I -E` when rg is missing. (Skipped: rg is installed.)
- [x] Rate limiter: add tokens_per_minute per provider (Groq free = 8K TPM). Done: TokenWindow in llm/ratelimit.py (SPEC §7, §9.1, §23.3).

## Next
- M4 is done (see above). All its wiring points were used: baseline station calls `record_baseline`, the Mapper
  station calls `write_test_commands`, the build loop builds a `GateContext` per builder run and calls
  `run_task_gate`, and `validate_commands` is now called when the Mapper assembles commands.json.
- M7 done (see above). Next in order: M5, M12, M6, M8 (see BUILD_PLAN.md "Order and schedule").
- M4 leaves clean seams for later milestones: the Reviewer slots between gate-pass and `approved` (M6); the Tester
  track + final gate + Fixer sit after `building` (M5); `shipping`/`ci_wait` + `GitHubVCS` are M10; `standards_check`
  on `GateContext` is still `None` until M12.

## For the human to check (first real run fixes)
- Re-run the same ticket on Groq. Expect: no escalation question on a 400; a depth-5 `list_files` now runs with
  "(depth clamped to 3)"; on an empty repo the Mapper makes no model call (decisions.md says so).
- Behaviour change: an HTTP 401/403/404 on the main model no longer tries the fallback model; the job fails with the
  error (SPEC §23.9). Say if you want fallback for those back.
- An empty project then goes to the baseline with no test command (generic runner); that path is still untested live.

## For the human to check (React dashboard)
- Build once (`npm --prefix frontend ci && npm --prefix frontend run build`), start `factory dashboard`, and click
  through a real run: Stop, answer a question, New run (incl. "Create new project here"), Models Save/Test, Compare.
  Checked so far only against synthetic runs in a browser, not end to end with a live run.

## For the human to check (M7.5)
- Start `factory dashboard` in a terminal WITHOUT `source secrets.env`: the Models page should show groq / gptoss with
  "set, ends in …" and Test should say OK (real network call); New run should start without the terminal keys.
- The first save from the Models page rewrites factory.yaml without its comments (the original is factory.yaml.bak).
- A secrets-file value now overrides the same name exported in the terminal (SPEC §23.8).

## For the human to check (M7)
- BUILD_PLAN M7 "Check it yourself": compare a status report character by character with the slides format
  (tests in `test_status.py` pin the AC-15.1 text from REQUIREMENTS.md — check that matches the slides too).
- Start `factory dashboard`, use New run on a practice repo, and watch the page follow the run; answer a question
  from the page. Try the missing-key message by starting the dashboard in a terminal without the keys loaded.
- "Create new project here" on an empty folder: the run will start on a repo with only an empty commit. Whether the
  Mapper/baseline handle a repo with no files is untested with a real model.
- Decisions worth a glance (SPEC §23.7): `dashboard --run` is optional; an outage's partial agent tokens are not
  counted; stations in the report are phases (`mapping` includes the baseline).

## For the human to check (M4)
- BUILD_PLAN M4 "Check it yourself": open a `runs/<id>/` from a real run and read files in station order
  (ticket.md → repo_map.md/commands.json/baseline.json → spec.md/acceptance.json → plan.json → tasks/<id>/run-*/… →
  summary.md). The e2e test asserts the structure but a real-model run on a practice ticket is the real check (needs
  a `factory.yaml` with a real provider and `factory run --ticket … --repo …`).
- Decision worth a glance: **task branches are `factory/<run_id>-<task_id>`**, not SPEC §12's
  `factory/<run_id>/<task_id>`, because the latter is an impossible git ref next to the run branch
  `factory/<run_id>`. Confirm you are happy with the sibling naming (recorded in §23.6). This is a genuine SPEC bug;
  §12 should be updated if you agree.
- A graceful STOP keeps `state.phase` at the in-progress phase (so resume continues) and only reports the outcome as
  stopped. If you expected `phase: stopped` persisted, see §23.6.
- M4 does **not** run a final gate, Tester, Reviewer or ship — those are M5/M6/M10. A gate pass is accepted as
  `approved` with no review round. summary.md marks each AC ✅/❌ by whether a merged task covers it (no hidden tests
  yet), and hidden-test pass rate shows 0/0.
- `request_dependency` installs for real over the network (JS/Python); only its input checks are tested offline
  (`tests/test_dependencies.py`). Review `stations/dependencies.py` before trusting it on a live run.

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
- Keys in ~/.config/factory/secrets.env (FACTORY_GROQ_KEY). The CLI and dashboard read it themselves (§23.14).
- factory.yaml is local and gitignored: one Groq provider, model gptoss = openai/gpt-oss-120b, no roles block.
- Groq free limits for gpt-oss-120b: 30 req/min, 1K req/day, 8K tokens/min, 200K tokens/day.
- Use `uv sync --extra dev`; run tests with `uv run pytest -q`.
