# Software Factory — Requirements

**Event:** Coditas AI FwD Buildathon, Saturday 12 December 2026
**Status:** v1.1 (frozen Friday 11 December, 2pm)
**Read with:** `SPEC.md` (how to build it), `ROLE_PROMPTS.md` (what each agent is told), `BUILD_PLAN.md` (build order)

---

## 1. Plain-language overview

We are building a **software factory**: a program that takes a written ticket (a problem statement) and, with no human editing any code, produces working, tested, committed code in an existing repository.

Inside, a team of AI agents works like a small engineering team. An analyst writes the spec, a tester writes tests from the spec, a planner splits the work into small tasks, builders write the code, and a reviewer checks it. Between every step, **automatic checks (gates)** decide whether work moves forward or goes back.

The factory must run on **free or open models** provided by the organisers on the day. It must **not depend on one specific model**: which model each agent uses is a config choice.

---

## 2. Event constraints (fixed by the organisers)

| ID | Constraint | Source |
| --- | --- | --- |
| C-1 | Once the problem is revealed, no person edits code. People may only watch, restart, and answer the factory's questions. | Rules slide: "Hands off" |
| C-2 | At run time the factory uses only free or open models. No Claude, no Opus. Models are provided by the organisers. | Rules slide: "Run on free models" |
| C-3 | Every run leaves a trail: commits, logs and cost. | Rules slide: "Leave a trail" |
| C-4 | The factory reports status every few minutes in a fixed format, written by the factory itself. | Status slide |
| C-5 | Judges test the result with hidden tests we have not seen. Nothing that worked before may break. | Judging slide, criterion 1 |
| C-6 | The factory works inside a codebase provided on the day (stack unknown in advance). | Buildathon slide |
| C-7 | Any tool may be used to **build** the factory, Claude included. | Rules slide: "Build with anything" |

---

## 3. Judging criteria and how we answer each

Criteria in order of weight. Criterion 1 counts "by far" the most.

| Rank | Criterion | Requirements that answer it |
| --- | --- | --- |
| 1 | The feature works (hidden tests pass, nothing earlier breaks) | FR-4, FR-5, FR-8, FR-9, FR-10 |
| 2 | Coditas standards (their rules, full build process) | FR-2, FR-7, FR-9, FR-21 |
| 3 | Runs alone (no person touching code) | FR-11, FR-12, NFR-1 |
| 4 | Agent team (clear jobs, clear handoffs) | FR-3 to FR-7, FR-13 |
| 5 | Checks itself (tests and reviews its own work) | FR-4, FR-7, FR-8, FR-9 |
| 6 | Knows the code (understands the codebase) | FR-2 |
| 7 | Cost and time (tokens and minutes) | FR-14, NFR-3, NFR-4 |
| 8 | Control screen (how we run and watch it) | FR-15, FR-16 |

---

## 4. Users

| User | What they do with the factory |
| --- | --- |
| Operator (our team on Saturday) | Configures models and tokens in the morning, starts the run, watches the control screen, answers questions, restarts after a crash. Never edits code. |
| Judge | Reads the status reports, commits, PR, logs and cost; runs hidden tests against the result. |
| Builder of the factory (us, using Claude Code, before Saturday) | Implements this spec; runs the practice evaluation to improve it. |

---

## 5. Functional requirements

Each requirement has an ID, a plain statement, and **acceptance criteria (AC)** that prove it is done. "Must" means required for Saturday; "Should" means do it if time allows.

### FR-1 Preflight check ("doctor") — Must

Before any agent runs, the factory checks that everything it needs works.

- AC-1.1 `factory doctor` validates `factory.yaml` and prints every problem found, not just the first.
- AC-1.2 It sends one tiny request to every model referenced in the config and reports which respond.
- AC-1.3 It verifies required binaries exist (`git`, `rg`) and reports optional ones (`gitleaks`, Playwright browsers, `opencode`).
- AC-1.4 If GitHub is enabled, it verifies the run token can read the target repo.
- AC-1.5 With `--repo`, it detects the test runner and build commands by heuristics (no agent) and runs them once as a smoke check. (The baseline itself is recorded at the start of every run, AC-2.6.)
- AC-1.6 `factory run` refuses to start if doctor fails, unless `--skip-doctor` is passed.

### FR-2 Understand the codebase (Mapper) — Must

- AC-2.1 Detects the stack from build files (`package.json`, `pom.xml`, `build.gradle(.kts)`, `pyproject.toml`, `requirements.txt`, `go.mod`, and similar).
- AC-2.2 Finds the build, lint, single-test and start commands. For known test runners, the exact test commands come from the runner adapter, so every step runs the same command.
- AC-2.3 Finds every rules or standards file: `AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `.cursor/rules/*`, any `*skill*` or `*standards*` markdown, `docs/**` style guides.
- AC-2.4 Writes `repo_map.md` with fixed headings (see SPEC §6.2) and `commands.json`.
- AC-2.5 The Mapper's part of `repo_map.md` stays under 3,000 tokens; standards packs and the baseline are added by code.
- AC-2.6 A baseline station (code) runs build, lint and the full test suite on the factory's own clone before any change and records `baseline.json`: build result, lint errors, and which tests pass.

### FR-3 Turn the ticket into a spec (Analyst / BA) — Must

- AC-3.1 Reads `ticket.md` and `repo_map.md`, writes `spec.md` with fixed sections (see SPEC §6.3).
- AC-3.2 Writes `acceptance.json`: a numbered list of testable acceptance criteria, each tagged `api`, `ui`, `logic` or `non_functional`.
- AC-3.3 Every sentence in the ticket that states a requirement maps to at least one acceptance criterion.
- AC-3.4 Unclear points become either a logged assumption in `decisions.md` or, if they block progress, a question to the operator (FR-12).

### FR-4 Write hidden tests from the spec (Tester) — Must

- AC-4.1 Writes tests **only** from `spec.md`, `acceptance.json` and `repo_map.md`. It reads code from a worktree pinned at the base commit, so it never sees the Builder's changes.
- AC-4.2 Tests use the repo's own test framework and conventions, and are stored **outside** every builder worktree (`runs/<id>/hidden_tests/`).
- AC-4.3 Every acceptance criterion tagged `api` or `logic` has at least one test, and every test name starts with its AC id. Every criterion tagged `ui` has at least one UI check in `ui_checks.json`.
- AC-4.4 Tests are run once against the unchanged code. A test for a new feature that already passes is flagged as suspicious in `decisions.md`.
- AC-4.5 The Tester runs in parallel with the Planner and Builders.

### FR-5 Plan small tasks (Planner) — Must

- AC-5.1 Writes `plan.json`: tasks with id, title, description, file hints, dependencies, covered acceptance IDs, and a check command.
- AC-5.2 The plan is validated by code: no dependency cycles, every acceptance criterion covered by at least one task, 1 to 12 tasks.
- AC-5.3 When the work spans more than one part (e.g. backend and frontend), the first task defines the **contract** (API shapes, shared types, schema) and every other task depends on it.
- AC-5.4 An invalid plan is sent back to the Planner with the validation errors, up to 2 times.

### FR-6 Build each task (Builder) — Must

- AC-6.1 One Builder agent per task, working in its own git worktree.
- AC-6.2 The Builder edits files with search-and-replace edits, runs the task's check command and unit tests, and finishes with a structured report.
- AC-6.3 Up to 5 builder runs per task; gate failures and review change requests both count. Each new run receives the exact feedback (gate output or blocking review issues).
- AC-6.4 The Builder may add new tests; it may not delete or weaken existing tests (enforced by FR-9).
- AC-6.5 New third-party dependencies are requested with the `request_dependency` tool; the orchestrator checks them by code and installs them (SPEC §10.5). The Builder never installs anything itself.

### FR-7 Review each task (Reviewer) — Must

- AC-7.1 A separate agent with its own prompt (and, if configured, its own model) reviews the task diff against `spec.md`, the task, and the repo's rules files.
- AC-7.2 Output is `review.json` with verdict `approve` or `changes` and a list of issues with severity.
- AC-7.3 Only `blocking` issues send the task back to the Builder. At most 2 review rounds per task; after that, a passing gate is enough and the task is approved with notes logged.
- AC-7.4 The Reviewer has read-only tools.

### FR-8 Check every task with code (Task gate) — Must

- AC-8.1 After each builder run, the orchestrator commits the work (including new and deleted files) and runs the gate on that commit.
- AC-8.2 **Ratchet, not "all green"** (real repos are often red at baseline): build passes if it passed at baseline; lint errors don't increase; every test that passed at baseline still passes (a newly failing one is re-run once to rule out flakiness); every test added in this task passes; the task's own check passes.
- AC-8.3 Integrity checks pass (FR-9).
- AC-8.4 A failing gate sends the task back to the Builder with the gate output.

### FR-9 Integrity and safety checks — Must

- AC-9.1 No existing test file has lines removed or changed (additions only). No changes to test-runner configuration, the `scripts` section of `package.json`, or existing snapshot files.
- AC-9.2 No skip or disable markers added (`@Disabled`, `@Ignore`, `.skip(`, `xit(`, `xdescribe(`, `pytest.mark.skip`, `t.Skip(` and similar).
- AC-9.3 No changes under `.github/workflows/` or other CI config.
- AC-9.4 No secrets in the diff (gitleaks if installed, otherwise the built-in regex list).
- AC-9.5 No writes outside the agent's worktree; no changes to `.git/`.
- AC-9.6 New dependencies are listed in the run summary; the Reviewer can ask for any of them to be removed.

### FR-10 Final gate — Must

- AC-10.1 After all tasks are merged into the run branch: full build, full existing test suite (ratchet against baseline), all hidden tests, UI checks, and secret scan.
- AC-10.2 UI checks: start the app, open each page at phone size (390×844) and desktop size (1440×900), save screenshots, perform the listed clicks, check expectations, and (optional) run an accessibility scan whose findings are reported as warnings. Pages behind login use the test-auth method the Mapper found.
- AC-10.3 On failure, the **Fixer** gets the failure **messages** (test name, assertion message, linked acceptance criterion) plus any failed or skipped tasks — never the hidden test source — and creates fix tasks. At most 3 final-gate cycles. A hidden test the Fixer flags as possibly wrong is re-checked by the Tester against the spec, once.

### FR-11 Runs alone and survives crashes — Must

- AC-11.1 One command starts a full run: `factory run --ticket ticket.md --repo <path>`. The factory works on its own clone; the source repo is never modified.
- AC-11.2 State is saved after every step. `factory run --resume <run_id>` continues from the last completed step after a crash or kill.
- AC-11.3 Stations are idempotent: re-running a finished station reuses its output files.
- AC-11.4 Every budget (steps, builder runs, review rounds, cycles, tokens, minutes) is enforced, so the run always ends.

### FR-12 Ask a human only when stuck — Must

- AC-12.1 Only the Analyst and the escalation path may ask questions; at most 3 per run.
- AC-12.2 Each question has options, a default, and a deadline (default 10 minutes).
- AC-12.3 Questions appear on the control screen and via `factory answer <run_id> <qid> "<text>"`.
- AC-12.4 If the deadline passes, the default is used and logged in `decisions.md`.
- AC-12.5 Every human input (answers, stops, resumes, change requests) is reported: listed in `summary.md` and in every report posted to the central URL (AC-15.3).

### FR-13 Written handoffs — Must

- AC-13.1 Every station reads its inputs from files and writes its outputs to files in `runs/<run_id>/` (SPEC §6).
- AC-13.2 Every agent transcript is saved under `runs/<run_id>/transcripts/`.

### FR-14 Run trail and cost — Must

- AC-14.1 Every model call, tool call, gate result and state change is one line in `events.jsonl`.
- AC-14.2 Tokens and cost are tracked per call, per role and per run, using the price table in config (free models count as $0 but tokens are still reported).
- AC-14.3 One commit per completed task on the run branch (squash merge). Each task branch keeps a commit per builder run as the detailed trail.
- AC-14.4 At the end, `summary.md` lists what was built, tests, commits, tokens, cost, minutes, decisions, and open issues.

### FR-15 Status report — Must

- AC-15.1 Every 3 minutes (configurable), the factory writes `status.md` in exactly this format, with numbers taken from state, never written by a model:

```
# status · team <team> · <HH:MM>
task: <n> of <total> · <current task title>
station: <station>
tests: <passing> of <total> passing
commits: <n> so far
cost: $<x.xx> so far
stuck on: <reason or "nothing">
```

- AC-15.2 Each report is also appended to `status.log` and printed to the console.
- AC-15.3 If `status.report_url` is set, each report is also POSTed there as JSON: tasks done, stage, cost, commits, tests, tokens, elapsed minutes and human inputs. A failed post never stops the run. (The organisers' central progress URL; their exact protocol is shared on the morning of the event.)

### FR-16 Control screen — Must

- AC-16.1 A local web page (`factory dashboard`) shows: current station, task list with status, tests, commits, tokens, cost, elapsed time, the latest status report, the last 50 events, screenshots, and open questions with an answer box.
- AC-16.2 A Stop (graceful) button; resuming is a CLI command shown on the page for copying. No button edits code.
- AC-16.3 Refreshes at least every 5 seconds. Binds to 127.0.0.1 by default.
- AC-16.4 A "New run" form on the control screen: a textarea for the ticket text, a repo path field and a Start button. It writes `ticket.md` and starts `factory run` as a background process with the same config; the page then follows that run. Only on 127.0.0.1. Before starting it checks that every API key env var the config needs is set in the dashboard's environment and refuses with a clear message if not (e.g. "FACTORY_GROQ_KEY is not set in the terminal that started the dashboard"). If the repo path does not exist or is an empty folder, the form offers "Create new project here": the folder is created, `git init` run and one empty initial commit made, then the run starts. A folder that already has files in it is never initialised.
- AC-16.5 A "Run report" page per run, computed from `events.jsonl` and `state.json`: a short "Where did it go" summary at the top (the 3 slowest stations, the 3 most token-heavy roles, any task with more than 2 builder runs); a timeline of stations with start, end and duration; tokens in/out and model calls per station and per role; loop counts (builder runs and review rounds per task, final-gate cycles, CI cycles, retries, fallbacks, tool denials); totals for tokens, cost and wall time; and a list of runs to compare side by side.
- AC-16.6 The same report as `factory report <run_id>` in the CLI (plain text) and as `runs/<run_id>/report.json`.
- AC-16.7 A side panel (hamburger) holds the run list, New run, Run report and Models; it works on a narrow window. A Models page adds OpenAI-compatible providers (presets OpenRouter, Groq, NVIDIA NIM, xAI, Custom) with their models, tests each model with the doctor ping, and chooses the default model and per-role models. Saving validates factory.yaml with the config loader before replacing it and keeps `factory.yaml.bak`. API keys are written only to `~/.config/factory/secrets.env` (mode 600), never to factory.yaml, logs, events or reports, and are shown only as "set" plus the last 4 characters; the dashboard loads that file itself and passes the keys to the runs it starts.

### FR-17 GitHub integration — Should (Must if the organisers use GitHub)

- AC-17.1 `factory setup-repo <url>` forks the repo using the setup token (if configured), waits until the fork is ready and clones it. Each run then creates its own branch `factory/<run_id>`.
- AC-17.2 The factory pushes the run branch and opens a PR whose body is generated from a template: spec summary, acceptance criteria with pass/fail, screenshots, tokens, cost, decisions.
- AC-17.3 It waits for CI checks on the PR. On failure it downloads the failed-step logs and turns them into fix tasks (at most 2 CI-fix cycles).
- AC-17.4 It merges only if `github.auto_merge: true` and all checks are green.
- AC-17.5 Optional: reads the ticket from a GitHub issue and posts status reports as issue comments.
- AC-17.6 All GitHub actions are done by orchestrator code, never by an agent.

### FR-18 Two interchangeable engines — Must (native), Should (OpenCode)

- AC-18.1 Native engine: our own agent loop (Path A).
- AC-18.2 OpenCode engine: each agent job runs as one `opencode run` call (Path B), with gstack/AI-DLC-derived prompts.
- AC-18.3 Engine is chosen per role in config. Both engines pass through the same gates.

### FR-19 Parallel builders — Should

- AC-19.1 Tasks whose dependencies are done run in parallel, up to `limits.max_parallel_agents` builders (default 1 = one builder at a time). The Tester always runs alongside, independent of this limit.
- AC-19.2 Each parallel task has its own worktree; the orchestrator merges finished tasks into the run branch one at a time and runs the task gate after each merge.
- AC-19.3 A merge conflict becomes a new "merge fix" task for a Builder.

### FR-20 Practice evaluation — Must

- AC-20.1 `factory eval` runs the factory on every ticket in `practice/tickets/`, each on a fresh clone of the practice repo.
- AC-20.2 After each run it applies that ticket's **judge tests** from `practice/judge_tests/<ticket>/` (never visible to the factory) and records pass rate, tokens, cost and minutes.
- AC-20.3 Prints a scoreboard and writes `eval/results.jsonl`, so we can compare configs (single model vs multi model, native vs OpenCode, sequential vs parallel).

### FR-21 Coditas standards packs — Must

The organisers named two Coditas standards a good factory should know and check on its own: **Potato** (Login with Coditas, docs: https://potato.coditas.org/docs/auth/overview) and **Sunset UI** (component library, docs: https://sunset-ui.therixai.com/docs/getting-started). Each standard must have three answers: what the rule is, where it is written, who checks it.

- AC-21.1 The factory ships a standards pack per standard: `standards/<name>/SKILL.md` (what to do and not do, with a correct usage example, under 500 words) and `standards/<name>/checks.yaml` (machine checks, SPEC §22).
- AC-21.2 The SKILL.md content is written from the official docs above, not from memory. Each rule cites the doc page it comes from.
- AC-21.3 The Mapper activates a pack **fully** when the repo uses it (dependency or import found), or as **guidance only** when just the ticket mentions login/auth (Potato) or screens/pages/UI (Sunset UI). Guidance level shows the rules but only blocks adding competing libraries; the factory never adds Potato or Sunset UI to a repo that doesn't use them unless the spec requires it. Active packs appear in the "Rules" section of `repo_map.md`. Rules files inside the target repo take priority over our packs when they conflict.
- AC-21.4 The Mapper lists in "Key files" one existing route protected by Potato and one existing screen built with Sunset UI, if present, so Builders copy the repo's existing usage.
- AC-21.5 The Mapper finds how existing tests handle authentication (mock session, test mode, helper) and records it in `repo_map.md`; the Tester must reuse it.
- AC-21.6 The task gate runs each active pack's checks on the diff (e.g. no new UI library besides Sunset UI; no hand-written login or password handling; Potato config read from env). A failed check sends the task back like any gate failure.
- AC-21.7 The Reviewer receives active pack rules and must cite the rule for any standards issue.

---

### FR-22 Absorb a change request mid-run — Must

The organisers send a change request while the factory runs; the factory must absorb it.

- AC-22.1 `factory change <run_id> FILE` hands the change request to a running, stopped or done run; it is recorded as a human input.
- AC-22.2 The run absorbs it before its next task (a done or stopped run on `--resume`): the ticket is amended, the spec is rewritten, already-merged work is kept, and only the remaining work is re-planned and built.
- AC-22.3 The old spec and plan are kept as a trail; a `change_request` event and a `decisions.md` line record it.

---

## 6. Non-functional requirements

| ID | Requirement | Measure |
| --- | --- | --- |
| NFR-1 | Reliability | A run on a practice ticket finishes (pass or fail with a summary) without crashing in 9 of 10 attempts. A killed run resumes. |
| NFR-2 | Model independence | Changing models requires only `factory.yaml` edits. The factory works with 1 model for all roles. Assumes models with native tool calling (capable open models, not frontier). JSON tool mode for models without it is optional. |
| NFR-3 | Rate-limit safety | A shared rate limiter per provider; HTTP 429 handled with backoff and fallback; never more than the configured requests per minute. |
| NFR-4 | Bounded cost and time | Defaults: max 120 minutes wall time, max 2M tokens per run; both configurable; hitting a budget ends the run with a summary. |
| NFR-5 | Least privilege | Each role gets only the tools its job needs (SPEC §8). Secrets are never in agent prompts, tool results, logs or subprocess environments. Local mode guards against accidents and test cheating, not deliberately malicious code; docker mode is the real isolation (SPEC §10.3a). |
| NFR-6 | Observability | Any failure can be traced from `events.jsonl` and transcripts without rerunning. |
| NFR-7 | Stack independence | Works on JavaScript/TypeScript, Java (Maven/Gradle), Python and Go repos at minimum. |
| NFR-8 | Portability | Runs on Linux and macOS laptops; Python 3.11+. Docker optional. |
| NFR-9 | Testability of the factory | The whole pipeline runs end to end with the fake model (no network) in under 2 minutes. |

---

## 7. Out of scope

- Deploying to production or canary releases.
- Editing CI pipelines.
- Multi-ticket backlogs (one ticket per run; `eval` loops over tickets).
- A hosted service: everything runs on the operator's machine.

---

## 8. Definition of done for Friday 2pm

1. `factory doctor` passes on two different practice repos.
2. `factory eval` runs all practice tickets with the native engine; scoreboard recorded.
3. The same with the OpenCode engine (if built); the better engine is set as default.
4. Kill-and-resume demonstrated once.
5. Status report and control screen working during a full run.
6. Saturday runbook written (`RUNBOOK.md`).

---

## 9. Open questions for the organisers

1. What is the rate limit (requests per minute and per day) of Saturday's models? How many models are offered? **Do they support native tool calling?** What context length?
2. Is the codebase on GitHub? Should PRs target the upstream repo or stay in our fork? Is merging allowed?
3. Does the codebase already use Potato and Sunset UI? Does it include its own rules files? How do its tests handle login?
4. Can the factory install packages from public registries during the run?
5. Where must the trail (commits, logs, cost) be left for judges?
