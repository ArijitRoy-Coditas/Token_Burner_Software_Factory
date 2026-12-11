# Buildathon evidence, 11 December 2026

Dedicated branch `buildathon/readiness-dec11` started at `ab62ec6`. Deadline 16:00 UTC (9:30 pm IST). Competition PDF pages 18–20 define priorities, runtime constraints and the reporting format. The 100-point scale in the owner brief is internal.

| Evidence | Observed result |
| --- | --- |
| First checkout regression, .venv/bin/pytest -ra | 875 passed, 8 failed, 1 skipped, 41.76 s. Included CLI, retry, commit, search and dashboard checks. |
| Focused rerun through uv run --frozen pytest | Untracked failing-test gate passed. Search fixture still failed because its explicit subprocess PATH is /usr/bin:/bin. |
| Real CLI slugify preflight | Run 20261211-183901-add-a-python-3b87. Local qwen3.5:4b returned HTTP 500 loading its multimodal projection. Stopped in 0.640 s; no generated commit, no tests executed. |
| Authentic run trail | status.md, status.log, events.jsonl, state.json, report.json and summary.md created. Preflight made a request; report counted zero role calls and zero tokens. |
| Previous Ubuntu slugify and Todo | No original run directories in this checkout or the usual Mac factory home. Historical failure causes remain unverified. |
| Runtime configuration | No active factory.yaml at checkout. Backup names Groq and NVIDIA endpoints. Endpoint billing and organizer authorization cannot be inferred from configured prices. |
| Claude engineering | Authenticated Desktop Code session attached to the dedicated branch. Bundled standalone CLI reports logged out. |

## Priority issues

- Critical: end-to-end functionality and hidden-test pass rates on real generated software require independent evidence.
- High: empty acceptance results, false completion, absent independent gates and repair need explicit tests at the public entry point.
- High: competition-day provider and Coditas standards require organizer materials. Potato and Sunset are named in the PDF; detailed standards have not been supplied.
- Medium: frontend needs a supported Node runtime; installed default is 20.10.0 while Vite requires 20.19+ or 22.12+.
- Low: legacy instructions reference an absent v1-saturday tag and unimplemented setup-repo and eval commands.

## Scoring

An unexecuted acceptance or hidden suite has an undefined pass rate. CLI preflight and deterministic fixture tests do not establish a live generated application pass. Keep the 90-point threshold unverified until independent end-to-end results support it.

## Verified improvements and runner environment

- Local commit 90aff48 rejects missing test, build and lint commands when the plan names them; a parsed suite with no executed test now fails a mandatory test check. An independent run of tests/test_gate_task_check.py passed all eight cases in 16.14 seconds. The deterministic full-run control verifies an unchecked task cannot merge. A separate real-model benchmark is required for functional credit.
- Built the dashboard using Node 22.24.0 and locked optional dependencies. Headless Chrome loaded the failed run at desktop 1280×800 and mobile 390×844, and showed its real preflight error, zero tests and zero commits. These are factory-dashboard checks only.
- Linux is the primary operating target. No native Linux execution was verified on this Mac. Linux-specific setup and preflight are in RUNBOOK.md.

### First dashboard-launched generation attempt

At 13:17 UTC Chrome submitted the slugify requirement and a tiny Python repo with an existing calculator regression through the dashboard New run form. HTTP 200 returned launch 92a3127c0870 and navigated to run 20261211-184720-add-a-python-b387. The local qwen2.5-coder:3b model passed provider and repository preflight. Mapping stopped after 15 calls and 42.86 seconds (28,213 input and 472 output tokens, zero provider charges). The model repeatedly wrote fenced JSON read_file requests as assistant text. The native engine required structured tool calls, nudged it, and honored the step bound. No generated files or commits reached the run branch; acceptance, hidden tests, build and deployment were never reached. This run gives a concrete cause for this attempt; it does not establish the cause of the earlier Ubuntu failures.

### NVIDIA runtime trial

- User requested NVIDIA instead of local Qwen. The Qwen run was stopped while mapping; it exercised tool calls but generated no code. No fallback to Qwen is configured.
- NVIDIA's free prototype endpoint for [Nemotron 3.5 Lightning 30B A3B](https://build.nvidia.com/nvidia/nemotron-3.5-lightning-30b-a3b) completed a synthetic tool-call round trip (0.99 s and 0.55 s; 361 and 385 tokens). This verifies entitlement and tool compatibility for that request, not an end-to-end pass.
- On commit `3f9e9f3`, live run `20261211-192959-extend-this-b596` reached Mapper, called real read-only tools, then failed in 80.34 s because its nested commands object was repeatedly sent as a JSON string. It never reached application code, acceptance tests, or a generated commit.
- Independent Tester/repair checkpoint `3f9e9f3`: 27 focused tests passed independently on macOS, including final-tree regression, acceptance isolation and bounded repair. Claude Code's full suite reported 911 passing. Application UI checks, actual Linux execution and the organizer's feature remain unverified.
- [Potato OAuth overview](https://potato.coditas.org/docs/auth/overview) and [quick start](https://potato.coditas.org/docs/auth/quick-start) were readable. For an applicable task, verify S256 PKCE, state and a server-side token exchange using non-production test registration and secrets kept server-side. This is documented guidance, not an implemented standards gate. The official Sunset UI guide required Google sign-in; use approved repo-local rules or supplied excerpts, and do not infer component/package requirements.
- The same NVIDIA fixture with the Mapper fix reached Analyst and passed the original test (1/1), then stopped on a string-encoded acceptance list. Run `20261211-194808-extend-this-fc6b`, 136.33 s command time; still no newly generated output. The next fix keeps normal schema validation and accepts only bounded structured JSON in the observed fields.
- Reviewer checkpoint `9bf2895` passed 23 independent offline checks including accounting, rejection/repair, and exhausted review budgets. Compatibility patch `8bdf414` passed 50 focused checks. Full independent factory suite on `8bdf414`: 951 passed, 1 skipped, 1 deprecation warning in 80.83 s on macOS. This still is not a live application acceptance result.

### Later real-model rehearsals

- Free NVIDIA Nemotron, role-specific native finish schemas, compact independent Tester and no paid fallback. The `clamp` run `20261211-202027-add-clamp-va-e478` generated a genuine change: 14 hidden tests and all seven independent holdout checks passed. The overall run did not pass: the gate rejected a different task for editing an existing test and another task was skipped. Do not use this as a fully green demonstration.
- `e123dc9` makes incomplete plans fail rather than displaying successful completion and catches unavailable planned checks. `76ce109` prevents already-detected dependency setup from being repeated as a build step. Existing-test protection remains enabled.
- Independent offline macOS regression before the duplicate-install fix: 980 passed, one skipped; after the fix, 21 focused Mapper and Planner cases passed. Linux and the organizer's feature remain untested.

### Verified specimens and gate failures

- `20261211-204821-extend-this-3544`: generated `slugify.py` in an isolated task branch; all 21 regular checks and eight independent black-box cases passed. The factory correctly failed because the Planner's mandatory target was the application source file, not a test. No task was merged in that run.
- `20261211-205633-add-clamp-va-e866`: the repair produced an independently approved and merged commit `08295b3`; 10/10 regular tests, 13/13 hidden tests, and 7/7 independent holdout cases passed on that tree. The overall run still failed because other required tasks were incomplete. Local log: 104 model calls, 339,814 input tokens, 13,421 output tokens, 281.22 seconds, $0.00 logged.
- `20261211-210725-extend-this-8fb4`: exact ticket evidence and all eight independent Tester batches validated. The Planner emitted a source-file test target and a terminal check-only task. Replaying the exact emitted plan through the opt-in normalization upgraded the checks to the full suite and retained the original criteria and dependencies. This replay is offline evidence only.
- Latest complete independent factory regression at this point: 997 passed, one skipped on macOS. Linux, generated-browser workflows, and the actual contest input were not verified. The default profile does not enable the opt-in station variants.

### Deadline handoff

- **Offline:** the full suite on `8bc2e88` passed 1,002 tests, with one skipped and one dependency deprecation warning, on macOS. `main` remained `ab62ec6`.
- **Latest live clamp demo:** `20261211-211845-in-the-exist-0249` executed indexed analysis, all eight independent Tester batches, planning, and the first build despite repeated free-endpoint HTTP 429 responses. The actual task commit `68a806a` passed the mandatory Reviewer and merged into the isolated synthetic run branch. The six named tests and all seven separate holdout checks passed. This is verification of the task artifact, not a full run pass; the second task and final gate still require verification.
- **Deliverables:** `RUNBOOK.md`, the verified local loopback dashboard (port 8768), and `.factory/buildathon-evidence/` with archived run reports, untouched synthetic baseline bundles, a secret-free rehearsal config, and unedited verified partial application files. No remote push or paid runtime was used in this preparation.
