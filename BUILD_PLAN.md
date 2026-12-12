# Build Plan

How to build the factory with Claude Code, alone, on one branch, between Thursday night and the Friday 2pm freeze.

**Working method:** one milestone = one Claude Code session = one commit + tag on `main`. Paste the milestone's prompt into Claude Code (plan mode first), let it build, run a fresh-eyes review, then **you** do the "Check it yourself" step before committing. Those checks are where you learn the concepts; don't skip them for M2 and M3 (safety).

Checkpoint after every milestone:
```
git add -A && git commit -m "M<#>: <name>" && git tag m<#>-done && git push --tags origin main
```
If a milestone goes badly: `git reset --hard m<previous>-done`.

---

## Order and schedule

Each step leaves a working state. Stop wherever time runs out.

| # | Milestone | Tier | When (target) |
| --- | --- | --- | --- |
| 1 | M0 skeleton, config, contracts, secrets | Core | Thu night |
| 2 | M1 model client | Core | Thu night |
| 3 | M2 tools, sandbox, native agent loop | Core | Thu night |
| 4 | M3 gates (commit-before-gate, ratchet, integrity, secrets) | Core | Thu night / Fri early |
| 5 | M4 thin slice end to end (**first working factory**) | Core | Fri 08:00–09:30 |
| 6 | M7 status report, dashboard, questions | Core | Fri 09:30–10:15 |
| 7 | M5 tester, hidden tests, final gate, UI checks, fixer | Core (FR-4, FR-10 are Musts) | Fri 10:15–11:30 |
| 8 | M12 standards packs (Potato, Sunset UI) | Core | Fri 11:30–12:15 (steps 1–3 can run any time earlier in a separate session) |
| 9 | M6 reviewer + dependency removal | Likely to pay off | Fri 12:15–12:45 |
| 10 | M8 practice tickets + eval | Core for testing | Write tickets any time; harness Fri 12:45–13:15 |
| – | M9 OpenCode, M10 GitHub, M11 parallel, JSON tool mode | Only if the scoreboard or organisers say so | After freeze-safe state |
| – | Docker mode, typosquatting check, issues as tickets, accessibility scan | Skip unless spare time | – |

Friday 13:15–14:00: run practice tickets, fix the top problem, tag `v1-saturday`, update `RUNBOOK.md`.

**Scope guard:** a feature stays only if it improves the practice scoreboard. If Claude Code adds anything not in `SPEC.md`, reject it.

---

## Setup (before M0)

1. The repo exists with these docs at the root and a `.gitignore` (`.env`, `runs/`, `workspace/`, `.factory/`, `__pycache__/`, `.venv/`).
2. Keys go in `~/.config/factory/secrets.env` (outside the repo, `chmod 600`), loaded with `set -a; source ~/.config/factory/secrets.env; set +a`. Never paste keys into Claude Code.
3. `factory.yaml` is created from `factory.yaml.example` **after M0** (M0 writes the example). It is gitignored.

---

## M0 — Skeleton, config, contracts, secrets

**Prompt for Claude Code:**
```
Read CLAUDE.md, REQUIREMENTS.md and SPEC.md fully.
Implement milestone M0 only:
- pyproject.toml with the dependencies from SPEC §2 plus jinja2, and a `factory` entry point (typer) with stub commands from SPEC §19.
- factory/secrets.py per SPEC §10.3 (get, is_set, redaction_values).
- factory/config.py: load and validate factory.yaml per SPEC §7 (including provider type fake, home, max_tokens), collecting ALL errors, using secrets.is_set only. Add factory.yaml.example exactly as SPEC §7.
- factory/models.py: pydantic models for every file contract in SPEC §6 (6.2 commands.json incl. standards and ui_auth, 6.3 acceptance.json, 6.4 manifest + ui_checks incl. auth flag, 6.5 plan, 6.6 builder_report, 6.7 review with both verdict rules, 6.8 gate results, 6.9 state incl. tester and builder_runs, 6.10 event incl. retry/fallback/dependency types, 6.11 question/answer, 6.12 agent output models and Question). Plan validation (§6.5) and fix-task validation (§11.7 step 7) as separate functions. source_quote substring check (§6.3) as a function.
- factory/runstore.py: run directory layout of SPEC §4, run_id format, atomic JSON writes.
- factory/events.py: events.jsonl writer with redaction via secrets.redaction_values.
- factory/engines/base.py: AgentJob (with workdir and write_base), AgentResult, Engine protocol from SPEC §8.1.
- Tests: config validation (including a one-model-only config and a fake-provider config being valid), plan and fix-task validation, review verdict rules, run_id uniqueness, atomic write, model round-trips.
Do not implement anything from later milestones.
```
**Done when:** `pytest` green; `factory --help` lists all commands.
**Check it yourself:** open `models.py` and match each model against SPEC §6. These contracts are the "handoffs written down" from the judging criteria.

---

## M1 — Model client

**Prompt:**
```
Implement milestone M1 per SPEC §9: llm/client.py (chat with native tool mode; json mode only as an extension point), llm/ratelimit.py (token bucket per provider + max_concurrent semaphore), retries and fallback exactly per the SPEC §9.2 table with retry/fallback events, llm/pricing.py, llm/cache.py (off by default), llm/fake.py (provider type fake, §9.4). Keys only via secrets.get.
Wire `factory doctor` to ping every configured model (AC-1.2) and check binaries (AC-1.3); with --repo, a build/test smoke check (AC-1.5).
Tests with httpx mocking: 429 with and without Retry-After, 5xx then success, fallback after exhaustion, token accounting when usage is missing.
```
**Done when:** `factory doctor` pings a real free model; tests green.
**Check it yourself:** temporarily set `requests_per_minute: 2` and watch the limiter queue calls. This is how you'll survive Saturday's rate limit.

---

## M2 — Tools, sandbox, native agent loop — safety critical

**Prompt:**
```
Implement milestone M2 per SPEC §8.1–8.4 and §10.1–10.3a:
- tools/ (list_files, read_file, search, write_file, edit_file, run, diff, request_dependency as a stub that calls an injectable handler, finish) and tools/registry.py enforcing the role permission matrix in §8.4, including per-role workdir and write_base.
- sandbox/paths.py (reads vs workdir, writes vs write_base, absolute paths rejected, .env* and secret files denied for read and write, always-deny write list), sandbox/commands.py (named commands only, test_single arg regex, shlex.split, never shell=True, timeout), sandbox/env.py (allowlist env). Denials return "DENIED: <reason>" and log tool_denied.
- engines/native.py: the agent loop in §8.2 (native tool mode), finish validation against the role's output model with up to 2 repairs, context trimming, transcripts, Jinja2 prompt rendering with StrictUndefined (§8.3).
- Tests from SPEC §21 for paths, commands, env and edit. Attack cases: ../ escape, absolute path, symlink escape, .git write, .github/workflows write, .env read and write, test_single arg injection with ; $( ) backticks and spaces, pytest node ids with :: and [ ] accepted.
```
**Done when:** all M2 tests green; a FakeLLM builder job edits a file in a fixture repo.
**Check it yourself:** read `sandbox/paths.py` and `sandbox/commands.py` line by line and try to break them by hand. Then read SPEC §10.3a so you can explain to a judge exactly what local mode protects and what it doesn't.

---

## M3 — Gates — safety critical

**Prompt:**
```
Implement milestone M3 per SPEC §11.1–11.4 and §11.6:
- gates/runner.py: runner detection and adapters that WRITE the exact test and test_single commands into commands.json, JUnit parsing to test IDs, generic fallback.
- Baseline recording into baseline.json (build result, lint error count, passing test IDs) as a reusable function for the baseline station.
- gates/task_gate.py: commit the worktree first (git add -A, including untracked), then integrity → build → lint → task check → full test → ratchet → secrets, producing gate.json per §6.8 with a concise feedback_for_builder.
- gates/ratchet.py with the full policy in §11.2 (build, lint, baseline subset, new tests pass, one flaky re-run, generic fallback).
- gates/integrity.py per §11.3 (removed test lines, skip markers, deleted test files, CI files, test-runner config, package.json scripts, existing snapshots).
- gates/secrets.py scanning only changed files.
- Tests from SPEC §21 for integrity, ratchet and gate commit (test_gate_commit.py). Fixture mini-repos for pytest and jest, including one that is red at baseline.
```
**Done when:** baseline recorded on the practice repo; every cheat in §11.3 is caught; a red-at-baseline repo can still pass the gate.
**Check it yourself:** in a practice repo, delete an assertion, add `.skip`, and edit `jest.config` to ignore a test, then run the task gate. All three must fail it. This is "nobody marks their own homework" made real.

---

## M4 — Thin slice end to end

**Prompt:**
```
Implement milestone M4: stations preflight, intake (own clone of --repo via LocalVCS, run branch), mapper (code detections + agent; code appends Baseline and standards later), baseline station, analyst (with source_quote check, assumptions to decisions.md, blocking_question via questions stub), planner (with plan validation and repair), builder (task lifecycle per SPEC §12: builder runs, gate, feedback), integrate (squash merge, one commit per task, skip post-merge gate when sequential), failed/skipped task handling per SPEC §5.3, reporting/summary.py; orchestrator.py state machine per SPEC §5.3 (single state writer, resume), budgets.py per §10.6.
Create prompts/*.md from ROLE_PROMPTS.md for mapper, analyst, planner, builder.
Tests: test_e2e_fake.py (full run on a fixture repo with FakeLLM under 2 minutes) and test_resume.py.
```
**Done when:** a real run on one practice ticket ends with `summary.md` and one commit per task; kill + `--resume` works.
**Check it yourself:** open `runs/<id>/` and read the files in station order. You should be able to follow the whole story from files alone.

---

## M7 — Status reporter, control screen, questions

**Prompt:**
```
Implement milestone M7: reporting/status.py per SPEC §14 with the exact format of AC-15.1 including idle/done states (test_status.py), dashboard/ per SPEC §15 (FastAPI + one static HTML page, polling every 3s, Stop button, copyable resume command, tester status, question cards), questions.py per SPEC §16 (escalation options), CLI commands answer <run_id> <qid>, stop, status, dashboard. Bind to 127.0.0.1. The dashboard and status thread only read state.
```
**Done when:** during a run, the page updates live and a question can be answered from it.
**Check it yourself:** compare a status report character by character with the format on the slides.

---

## M5 — Tester, final gate, UI checks, fixer

**Prompt:**
```
Implement milestone M5:
- stations/tester.py: background job on the tester track (SPEC §5.1), workdir wt/_tester pinned at the base commit, write_base runs/<id>/hidden_tests/files/, manifest with per-test AC ids, red check per AC-4.4 by station code in a throwaway red/ worktree (SPEC §6.4).
- gates/ui.py per §11.5 (Playwright, phone 390x844 and desktop 1440x900, screenshots, auth via commands.json.ui_auth, a11y as warnings only).
- gates/final_gate.py per §11.7 including standards checks on the whole diff and JUnit-message-only feedback (no stack traces or code frames from hidden tests).
- Fixer loop (prompts/fixer.md, fix-task validation, max final_gate_max_cycles) and the suspect-hidden-test re-check by the Tester (§11.7 step 8, prompts/tester_recheck.md).
- A test that greps all builder transcripts of a fake run for hidden test content and fails if any appears.
```
**Done when:** final gate runs hidden tests + UI checks on a practice ticket; screenshots saved; a failure produces fix tasks.
**Check it yourself:** read builder transcripts and confirm no hidden test code reached them.

---

## M12 — Organiser standards packs

Steps 1–3 need no factory code: run them in a separate Claude Code session any time. Step 4 needs M3 and M4.

**Prompt:**
```
Read REQUIREMENTS.md FR-21 and SPEC §22.
1. Read the official docs yourself: Potato (the organisers' single sign-on; docs linked in the organisers' materials) and every linked page needed for integration and testing; Sunset UI https://sunset-ui.therixai.com/docs/getting-started and its component list.
2. Write standards/potato/SKILL.md and standards/sunset-ui/SKILL.md in the exact section format of SPEC §22.1, under 500 words each, every rule linking the doc page it comes from. Use only facts from the docs; if something is unclear, write it as an open question at the end instead of guessing.
3. Write standards/<name>/checks.yaml per SPEC §22.2 with the real package names, import paths and auth helpers from the docs.
4. Implement gates/standards.py (three check kinds, block vs warn), Mapper activation with full vs guidance levels per §22.3 (code appends SKILL.md to repo_map Rules), and test_standards.py with fixture diffs.
Report the open questions you found.
```
**Done when:** on a practice repo that uses Sunset UI, adding `@mui/material` or a raw login form fails the task gate with the rule id; on a repo without Sunset UI, a UI ticket shows guidance but doesn't force Sunset in.
**Check it yourself:** read both SKILL.md files against the docs. Bring open questions to the organisers on Saturday morning.

---

## M6 — Reviewer

**Prompt:**
```
Implement milestone M6: stations/reviewer.py with read-only tools + diff (workdir = task worktree), review rounds and builder-run counting per SPEC §12 task lifecycle and AC-7.3, installed dependencies listed in the reviewer input with removal as a blocking issue, active standards rules and warnings passed in. Use the reviewer model from config (may differ from builder). Do not implement the typosquatting check.
```
**Done when:** a planted bug (e.g. missing input validation) gets a `changes` verdict and is fixed in the next builder run.

---

## M8 — Practice tickets and evaluation

**Content (you write this, not Claude Code):** pick one small web app repo with a backend, a frontend and existing tests. Write 3–4 tickets in plain language like the organisers would: one API feature, one page that must work on phone, one bug fix, optionally one backend + frontend change. For judge tests, either write them yourself or use a **separate** Claude Code session told: "Read only practice/tickets/<x>.md and the practice repo; do not read anything under factory/ or prompts/."

**Prompt:**
```
Implement milestone M8 per SPEC §18: practice/repos.yaml, `factory eval` with --label and --only (cache forced off), judge tests applied after each run, eval/results.jsonl, scoreboard grouped by label.
```
**Done when:** `factory eval --label baseline` prints a scoreboard.

---

## Optional milestones (only with evidence they help)

**M9 OpenCode engine:** `Implement SPEC §17: engines/opencode.py for read-only roles first; builder only if OpenCode permissions can restrict bash to named commands. Same prompts + Path B suffix. Job holds a provider concurrency slot. Do not install or vendor gstack.`

**M10 GitHub:** `Implement SPEC §13: vcs/github.py, setup-repo (fork + clone into <home>/sources, no branch), push, PR body, wait_for_checks with no_ci after 3 minutes, CI-fix loop via fixer, merge only if auto_merge. Secrets only via secrets.get; extend test_tokens.py.`

**M11 Parallel builders:** `Implement SPEC §12 scheduler: thread pool of max_parallel_agents builders over the task DAG, worktree per task, merge lock, post-merge gate, merge_fix tasks carrying the original diff. max_parallel_agents=1 behaviour must stay identical.`

---

## Friday testing: evaluation matrix

Run these labels on all practice tickets and compare judge-test pass rate, tokens and minutes:

| Label | Config |
| --- | --- |
| `one-model` | One model for every role |
| `split` | Strong model for analyst/planner/reviewer, fast model for builder |
| `review-other` | As split, reviewer on a different model |
| `parallel-2` | Best of the above with `max_parallel_agents: 2` (only if M11 built) |

Pick the winner as `factory.yaml` defaults. Read failed transcripts and fix the **prompt or gate**, never the practice ticket.
